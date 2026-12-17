import 'package:dio/dio.dart';
import 'package:echo_app/core/network/dio_client.dart';
import 'package:echo_app/features/chat/data/chat_api.dart';
import 'package:echo_app/features/chat/data/chat_providers.dart';
import 'package:echo_app/features/chat/data/dto/chat_dtos.dart';
import 'package:echo_app/features/chat/presentation/confirmations_page.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  testWidgets('shows server operation details and confirms once', (tester) async {
    final api = _FakeChatApi(
      items: <ChatConfirmationDto>[_pending('c-1', '日程A')],
    );

    await tester.pumpWidget(_host(api));
    await tester.pump();

    expect(find.textContaining('取消日程'), findsOneWidget);
    expect(find.textContaining('日程A'), findsOneWidget);
    expect(find.textContaining('"schedule_id": "sched-1"'), findsOneWidget);
    expect(find.text('等待确认'), findsOneWidget);

    await tester.tap(find.byKey(const ValueKey<String>('confirm-c-1')));
    await tester.pump();

    expect(api.confirmed, <String>['c-1']);
    expect(find.text('已执行'), findsOneWidget);
    expect(find.byKey(const ValueKey<String>('confirm-c-1')), findsNothing);
    expect(find.text('已执行指定操作'), findsOneWidget);
  });

  testWidgets('rejecting never calls confirm and shows closed state', (tester) async {
    final api = _FakeChatApi(
      items: <ChatConfirmationDto>[_pending('c-2', '日程B')],
    );

    await tester.pumpWidget(_host(api));
    await tester.pump();
    await tester.tap(find.byKey(const ValueKey<String>('reject-c-2')));
    await tester.pump();

    expect(api.rejected, <String>['c-2']);
    expect(api.confirmed, isEmpty);
    expect(find.text('已拒绝'), findsOneWidget);
    expect(find.text('已拒绝，该操作不会执行'), findsOneWidget);
  });
}

Widget _host(_FakeChatApi api) {
  return ProviderScope(
    overrides: [chatApiProvider.overrideWithValue(api)],
    child: const MaterialApp(home: ConfirmationsPage()),
  );
}

ChatConfirmationDto _pending(String id, String label) {
  return ChatConfirmationDto(
    confirmationId: id,
    status: 'pending',
    toolName: 'cancel_chat_schedule',
    arguments: <String, dynamic>{'schedule_id': 'sched-1', 'label': label},
    effectType: 'schedule_cancel',
    createdAt: DateTime.utc(2026, 12, 1, 10),
    expiresAt: DateTime.utc(2026, 12, 1, 10, 10),
  );
}

class _FakeChatApi extends ChatApi {
  _FakeChatApi({required this.items}) : super(DioClient(Dio()));

  final List<ChatConfirmationDto> items;
  final List<String> confirmed = <String>[];
  final List<String> rejected = <String>[];

  @override
  Future<List<ChatConfirmationDto>> listConfirmations() async => items;

  @override
  Future<ChatConfirmationDto> confirmOperation(String confirmationId) async {
    confirmed.add(confirmationId);
    return ChatConfirmationDto(
      confirmationId: confirmationId,
      status: 'confirmed',
      toolName: 'cancel_chat_schedule',
      arguments: items.first.arguments,
      effectType: 'schedule_cancel',
      createdAt: items.first.createdAt,
      expiresAt: items.first.expiresAt,
      resultStatus: 'completed',
    );
  }

  @override
  Future<ChatConfirmationDto> rejectOperation(String confirmationId) async {
    rejected.add(confirmationId);
    return ChatConfirmationDto(
      confirmationId: confirmationId,
      status: 'rejected',
      toolName: 'cancel_chat_schedule',
      arguments: items.first.arguments,
      effectType: 'schedule_cancel',
      createdAt: items.first.createdAt,
      expiresAt: items.first.expiresAt,
    );
  }
}
