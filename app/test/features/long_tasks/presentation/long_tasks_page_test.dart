import 'package:dio/dio.dart';
import 'package:echo_app/core/di/providers.dart';
import 'package:echo_app/core/network/dio_client.dart';
import 'package:echo_app/features/long_tasks/presentation/long_tasks_page.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  testWidgets('requires all three materials and creates a linked task', (
    tester,
  ) async {
    final server = _TaskServer();
    await _pumpWorkbench(tester, server, conversationId: 'conversation-1');
    expect(find.text('还没有长期任务'), findsOneWidget);

    await _tap(tester, find.text('新建长期任务'));
    await _tap(tester, find.text('创建长期任务'));
    expect(server.created, isNull);
    expect(find.text('请填写任务目标'), findsOneWidget);

    await _enter(tester, '任务目标', '比较三篇论文的研究动机');
    for (var index = 1; index <= 3; index++) {
      await _enter(tester, '材料 $index 标题', '论文 $index');
      await _enter(tester, '材料 $index 正文', '摘要 $index');
    }
    await _tap(tester, find.text('完成时在聊天提醒我'));
    server.failFirstCreate = true;
    await _tap(tester, find.text('创建长期任务'));
    expect(find.text('未收到创建结果，请先在任务列表确认后再提交。'), findsOneWidget);
    await _tap(tester, find.text('创建长期任务'));

    expect(server.createKeys, hasLength(2));
    expect(server.createKeys.first, allOf(isA<String>(), isNotEmpty));
    expect(server.createKeys.last, server.createKeys.first);
    expect(server.created, {
      'goal': '比较三篇论文的研究动机',
      'conversation_id': 'conversation-1',
      'materials': [
        {'title': '论文 1', 'text': '摘要 1'},
        {'title': '论文 2', 'text': '摘要 2'},
        {'title': '论文 3', 'text': '摘要 3'},
      ],
      'notify_on_completion': true,
    });
    expect(find.text('任务详情'), findsOneWidget);
    expect(find.text('排队中'), findsOneWidget);
    expect(find.text('完成时将在聊天提醒'), findsOneWidget);

    await _tap(tester, find.byTooltip('Back'));
    expect(find.text('比较三篇论文的研究动机'), findsOneWidget);
    await tester.pumpWidget(const SizedBox.shrink());
  });

  testWidgets('pauses, excludes one material and resumes to a result', (
    tester,
  ) async {
    final server = _TaskServer(status: 'running', completed: 1);
    await _pumpWorkbench(tester, server);
    await _tap(tester, find.text(_TaskServer.goal));
    expect(find.text('已处理 1/3 份材料'), findsOneWidget);
    expect(find.text('排除'), findsNothing);

    await _tap(tester, find.text('暂停'));
    expect(find.text('正在暂停'), findsOneWidget);
    expect(find.text('继续'), findsNothing);
    expect(server.controls.single, {'action': 'pause'});

    server.status = 'paused';
    await tester.pump(const Duration(seconds: 5));
    await tester.pumpAndSettle();
    expect(find.text('已暂停'), findsOneWidget);
    final paper = find.byKey(const ValueKey('long-task-material-material-2'));
    await _tap(tester, find.descendant(of: paper, matching: find.text('排除')));
    await _tap(tester, find.text('确认排除'));
    expect(server.controls.last, {
      'action': 'exclude',
      'material_id': 'material-2',
    });
    expect(
      find.descendant(of: paper, matching: find.text('已排除')),
      findsOneWidget,
    );
    expect(find.text('已暂停'), findsOneWidget);
    expect(find.text('已处理 1/2 份材料'), findsOneWidget);

    await _tap(tester, find.text('继续'));
    expect(server.controls.last, {'action': 'resume'});
    expect(find.text('排队中'), findsOneWidget);

    server
      ..status = 'completed'
      ..completed = 2
      ..result = '论文 1 与论文 3 的研究动机对比';
    await tester.pump(const Duration(seconds: 5));
    await tester.pumpAndSettle();
    expect(find.text('已完成'), findsOneWidget);
    expect(find.text(server.result!), findsOneWidget);
    expect(find.text('完成时只在任务详情显示结果'), findsOneWidget);
    expect(find.text('取消任务'), findsNothing);
    await tester.pumpWidget(const SizedBox.shrink());
  });

  testWidgets('cancels only after confirmation and keeps the record', (
    tester,
  ) async {
    final server = _TaskServer(status: 'running');
    await _pumpWorkbench(tester, server);
    await _tap(tester, find.text(_TaskServer.goal));
    await _tap(tester, find.text('取消任务'));
    await _tap(tester, find.text('取消'));
    expect(server.controls, isEmpty);

    await _tap(tester, find.text('取消任务'));
    await _tap(tester, find.text('确认取消'));
    expect(server.controls.single, {'action': 'cancel'});
    expect(find.text('已取消'), findsOneWidget);

    await _tap(tester, find.byTooltip('Back'));
    expect(find.text(_TaskServer.goal), findsOneWidget);
    expect(find.text('已取消'), findsOneWidget);
    await tester.pumpWidget(const SizedBox.shrink());
  });
}

Future<void> _pumpWorkbench(
  WidgetTester tester,
  _TaskServer server, {
  String? conversationId,
}) async {
  tester.binding.handleAppLifecycleStateChanged(AppLifecycleState.resumed);
  await tester.binding.setSurfaceSize(const Size(420, 900));
  addTearDown(() => tester.binding.setSurfaceSize(null));
  await tester.pumpWidget(
    ProviderScope(
      overrides: [
        authenticatedDioClientProvider.overrideWithValue(server.client),
      ],
      child: MaterialApp(home: LongTasksPage(conversationId: conversationId)),
    ),
  );
  await tester.pumpAndSettle();
}

Future<void> _tap(WidgetTester tester, Finder finder) async {
  await tester.ensureVisible(finder);
  await tester.tap(finder);
  await tester.pumpAndSettle();
}

Future<void> _enter(WidgetTester tester, String label, String value) async {
  final field = find.ancestor(
    of: find.text(label),
    matching: find.byType(TextFormField),
  );
  await tester.ensureVisible(field);
  await tester.enterText(field, value);
  await tester.pumpAndSettle();
}

class _TaskServer {
  _TaskServer({this.status, this.completed = 0}) {
    final dio = Dio(BaseOptions(baseUrl: 'https://echo.example.test'));
    dio.interceptors.add(InterceptorsWrapper(onRequest: _respond));
    client = DioClient(dio);
  }

  static const goal = '比较三篇论文的研究动机';
  late final DioClient client;
  final controls = <Map<String, dynamic>>[];
  final excluded = <String>{};
  final createKeys = <Object?>[];
  bool failFirstCreate = false;
  Map<String, dynamic>? created;
  String? status;
  int completed;
  String? result;

  Map<String, dynamic> get _task => <String, dynamic>{
    'task_id': 'task-1',
    'goal': goal,
    'status': status,
    'materials': [
      for (var index = 1; index <= 3; index++)
        {
          'material_id': 'material-$index',
          'title': '论文 $index',
          'included': !excluded.contains('material-$index'),
        },
    ],
    'progress': {'completed': completed, 'total': 3 - excluded.length},
    'result': result,
    'notify_on_completion': created?['notify_on_completion'] ?? false,
    'created_at': '2026-12-21T10:00:00Z',
    'updated_at': '2026-12-21T10:01:00Z',
  };

  void _respond(RequestOptions request, RequestInterceptorHandler handler) {
    final Map<String, dynamic> response;
    switch ((request.method, request.path)) {
      case ('GET', '/agent/tasks'):
        response = {
          'items': [if (status != null) _task],
        };
      case ('POST', '/agent/tasks'):
        createKeys.add(request.headers['Idempotency-Key']);
        if (failFirstCreate && createKeys.length == 1) {
          handler.reject(
            DioException(
              requestOptions: request,
              type: DioExceptionType.receiveTimeout,
            ),
          );
          return;
        }
        created = request.data as Map<String, dynamic>;
        status = 'queued';
        response = _task;
      case ('GET', '/agent/tasks/task-1'):
        response = _task;
      case ('POST', '/agent/tasks/task-1/control'):
        final body = request.data as Map<String, dynamic>;
        controls.add(body);
        switch (body['action']) {
          case 'pause':
            status = 'pausing';
          case 'exclude':
            excluded.add(body['material_id'] as String);
          case 'resume':
            status = 'queued';
          case 'cancel':
            status = 'cancelled';
          default:
            fail('Unexpected action: ${body['action']}');
        }
        response = _task;
      default:
        fail('Unexpected request: ${request.method} ${request.path}');
    }
    handler.resolve(
      Response(requestOptions: request, data: response, statusCode: 200),
    );
  }
}
