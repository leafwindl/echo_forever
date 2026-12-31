import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:dio/dio.dart';
import 'package:dio/io.dart';
import 'package:echo_app/core/network/dio_client.dart';
import 'package:echo_app/features/chat/data/chat_api.dart';
import 'package:echo_app/features/chat/data/chat_providers.dart';
import 'package:echo_app/features/chat/presentation/confirmations_page.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';

// Bypass the widget test's synthetic HTTP responses for the loopback trial.
class _LocalHttpOverrides extends HttpOverrides {}

void main() {
  final python = Platform.environment['ECHO_TRIAL_PYTHON'];
  testWidgets('authenticated confirmation screen against local FastAPI', (
    tester,
  ) async {
    tester.view.devicePixelRatio = 1;
    tester.view.physicalSize = const Size(1000, 1600);
    addTearDown(tester.view.resetPhysicalSize);
    addTearDown(tester.view.resetDevicePixelRatio);
    final trial = (await tester.runAsync(() async {
      final fixture = await Process.start(python!, [
        '-B',
        '../Echo-backend/tests/run_flutter_confirmation_trial.py',
      ]);
      unawaited(fixture.stderr.drain<void>());
      addTearDown(() => fixture.kill());
      final line = await fixture.stdout
          .transform(utf8.decoder)
          .transform(const LineSplitter())
          .first
          .timeout(const Duration(seconds: 20));
      return (fixture, (jsonDecode(line) as Map).cast<String, String>());
    }))!;
    final (server, caseData) = trial;
    Dio connection(String user) {
      final dio = Dio(
        BaseOptions(
          baseUrl: caseData['url']!,
          headers: {'Authorization': 'Bearer ${caseData[user]}'},
          receiveTimeout: const Duration(seconds: 4),
          connectTimeout: const Duration(seconds: 4),
        ),
      );
      dio.httpClientAdapter = IOHttpClientAdapter(
        createHttpClient: () =>
            _LocalHttpOverrides().createHttpClient(null)
              ..findProxy = (_) => 'DIRECT',
      );
      return dio;
    }

    final owner = connection('owner');
    final stranger = connection('other');
    addTearDown(owner.close);
    addTearDown(stranger.close);
    await tester.runAsync(() async {
      final others = await ChatApi(DioClient(stranger)).listConfirmations();
      expect(others, isEmpty);
      await expectLater(
        stranger.post('/chat/confirmations/${caseData['approved']}/confirm'),
        throwsA(
          isA<DioException>().having(
            (e) => e.response?.statusCode,
            'status',
            404,
          ),
        ),
      );
      await tester.pumpWidget(
        ProviderScope(
          overrides: [
            chatApiProvider.overrideWithValue(ChatApi(DioClient(owner))),
          ],
          child: const MaterialApp(home: ConfirmationsPage()),
        ),
      );
    });
    final confirm = find.byKey(ValueKey('confirm-${caseData['approved']}'));
    final reject = find.byKey(ValueKey('reject-${caseData['rejected']}'));
    Future<void> show(Finder target) async {
      for (
        var attempt = 0;
        attempt < 40 && target.evaluate().isEmpty;
        attempt++
      ) {
        await tester.runAsync(
          () => Future<void>.delayed(const Duration(milliseconds: 50)),
        );
        await tester.pump();
      }
      expect(target, findsOneWidget);
    }

    await show(confirm);
    expect(find.textContaining('trial-approved'), findsWidgets);
    expect(
      find.byKey(ValueKey('confirm-${caseData['expired']}')),
      findsNothing,
    );
    await tester.runAsync(() => tester.tap(confirm));
    await show(find.text('已执行指定操作'));
    await tester.pump(const Duration(seconds: 5));
    await tester.ensureVisible(reject);
    await tester.runAsync(() => tester.tap(reject));
    await show(find.text('已拒绝'));
    await tester.runAsync(() async {
      for (final label in ['approved', 'rejected', 'expired']) {
        await expectLater(
          owner.post('/chat/confirmations/${caseData[label]}/confirm'),
          throwsA(
            isA<DioException>().having(
              (e) => e.response?.statusCode,
              'status',
              label == 'expired' ? 410 : 409,
            ),
          ),
        );
      }
      server.stdin.writeln('verify');
      await server.stdin.close();
      expect(await server.exitCode.timeout(const Duration(seconds: 8)), 0);
    });
    await tester.pumpWidget(const SizedBox.shrink());
  }, skip: python == null);
}
