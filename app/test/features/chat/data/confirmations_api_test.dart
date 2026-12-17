import 'package:dio/dio.dart';
import 'package:echo_app/core/network/dio_client.dart';
import 'package:echo_app/features/chat/data/chat_api.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  test('lists confirmations from authenticated chat endpoint', () async {
    final client = _FakeDioClient(
      getResponse: <dynamic>[
        <String, dynamic>{
          'confirmation_id': 'c-1',
          'status': 'pending',
          'tool_name': 'cancel_chat_schedule',
          'arguments': <String, dynamic>{'schedule_id': 'sched-1'},
          'effect_type': 'schedule_cancel',
          'created_at': '2026-12-01T10:00:00Z',
          'expires_at': '2026-12-01T10:10:00Z',
        },
      ],
    );

    final items = await ChatApi(client).listConfirmations();

    expect(client.getPath, '/chat/confirmations');
    expect(items.single.confirmationId, 'c-1');
    expect(items.single.arguments['schedule_id'], 'sched-1');
    expect(items.single.isPending, isTrue);
  });

  test('confirms and rejects through encoded server paths', () async {
    final client = _FakeDioClient(
      postResponse: <String, dynamic>{
        'confirmation_id': 'c/1',
        'status': 'confirmed',
        'tool_name': 'cancel_chat_schedule',
        'arguments': <String, dynamic>{'schedule_id': 'sched-1'},
        'effect_type': 'schedule_cancel',
        'result_status': 'completed',
      },
    );
    final api = ChatApi(client);

    final confirmed = await api.confirmOperation('c/1');
    expect(client.postPaths.last, '/chat/confirmations/c%2F1/confirm');
    expect(confirmed.resultStatus, 'completed');

    await api.rejectOperation('c 2');
    expect(client.postPaths.last, '/chat/confirmations/c%202/reject');
  });
}

class _FakeDioClient extends DioClient {
  _FakeDioClient({this.getResponse, this.postResponse}) : super(Dio());

  final Object? getResponse;
  final Map<String, dynamic>? postResponse;
  String? getPath;
  final List<String> postPaths = <String>[];

  @override
  Future<Response<T>> get<T>(
    String path, {
    Map<String, dynamic>? queryParameters,
    Options? options,
    CancelToken? cancelToken,
  }) async {
    getPath = path;
    return Response<T>(
      data: getResponse as T,
      requestOptions: RequestOptions(path: path),
    );
  }

  @override
  Future<Response<T>> post<T>(
    String path, {
    Object? data,
    Map<String, dynamic>? queryParameters,
    Options? options,
    CancelToken? cancelToken,
  }) async {
    postPaths.add(path);
    return Response<T>(
      data: postResponse as T,
      requestOptions: RequestOptions(path: path),
    );
  }
}
