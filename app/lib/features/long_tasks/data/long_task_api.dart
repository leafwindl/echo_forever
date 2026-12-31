import 'package:dio/dio.dart';
import 'package:echo_app/core/di/providers.dart';
import 'package:echo_app/core/network/dio_client.dart';
import 'package:echo_app/core/network/endpoints.dart';
import 'package:echo_app/features/long_tasks/data/long_task.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

final longTaskApiProvider = Provider<LongTaskApi>((ref) {
  return LongTaskApi(ref.watch(authenticatedDioClientProvider));
});

class LongTaskApi {
  const LongTaskApi(this._client);

  final DioClient _client;

  Future<List<LongTask>> listTasks() async {
    final response = await _client.get<Map<String, dynamic>>(
      Endpoints.agentTasks,
    );
    return (response.data!['items'] as List<dynamic>)
        .cast<Map<String, dynamic>>()
        .map(LongTask.fromJson)
        .toList(growable: false);
  }

  Future<LongTask> createTask({
    required String goal,
    required List<LongTaskInputMaterial> materials,
    required bool notifyOnCompletion,
    String? conversationId,
    String? requestId,
  }) async {
    final response = await _client.post<Map<String, dynamic>>(
      Endpoints.agentTasks,
      options: requestId == null
          ? null
          : Options(headers: {'Idempotency-Key': requestId}),
      data: <String, dynamic>{
        'goal': goal,
        if (conversationId != null && conversationId.isNotEmpty)
          'conversation_id': conversationId,
        'materials': materials.map((material) => material.toJson()).toList(),
        'notify_on_completion': notifyOnCompletion,
      },
    );
    return LongTask.fromJson(response.data!);
  }

  Future<LongTask> getTask(String taskId, {CancelToken? cancelToken}) async {
    final response = await _client.get<Map<String, dynamic>>(
      Endpoints.agentTask(taskId),
      cancelToken: cancelToken,
    );
    return LongTask.fromJson(response.data!);
  }

  Future<LongTask> controlTask(
    String taskId,
    LongTaskAction action, {
    String? materialId,
  }) async {
    final response = await _client.post<Map<String, dynamic>>(
      Endpoints.agentTaskControl(taskId),
      data: <String, dynamic>{
        'action': action.name,
        'material_id': ?materialId,
      },
    );
    return LongTask.fromJson(response.data!);
  }
}
