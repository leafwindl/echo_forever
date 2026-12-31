import 'dart:async';

import 'package:dio/dio.dart';
import 'package:echo_app/core/errors/app_exception.dart';
import 'package:echo_app/features/long_tasks/data/long_task.dart';
import 'package:echo_app/features/long_tasks/data/long_task_api.dart';
import 'package:echo_app/features/long_tasks/presentation/long_task_widgets.dart';
import 'package:echo_app/shared/widgets/confirm_action_sheet.dart';
import 'package:echo_app/shared/widgets/echo_error_view.dart';
import 'package:echo_app/shared/widgets/echo_loading_view.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

class LongTaskDetailPage extends ConsumerStatefulWidget {
  const LongTaskDetailPage({required this.taskId, super.key});

  final String taskId;

  @override
  ConsumerState<LongTaskDetailPage> createState() => _LongTaskDetailPageState();
}

class _LongTaskDetailPageState extends ConsumerState<LongTaskDetailPage> {
  late final Timer _pollTimer;
  CancelToken? _read;
  LongTask? _task;
  bool _acting = false;
  String? _loadError;
  String? _controlError;

  @override
  void initState() {
    super.initState();
    unawaited(_refresh());
    _pollTimer = Timer.periodic(longTaskRefreshInterval, (_) {
      if (ModalRoute.of(context)?.isCurrent == true &&
          WidgetsBinding.instance.lifecycleState == AppLifecycleState.resumed &&
          (_task?.status.canCancel ?? false)) {
        unawaited(_refresh());
      }
    });
  }

  @override
  void dispose() {
    _pollTimer.cancel();
    _read?.cancel();
    super.dispose();
  }

  Future<void> _refresh() async {
    if (_acting || _read != null) return;
    final request = CancelToken();
    _read = request;
    try {
      final task = await ref
          .read(longTaskApiProvider)
          .getTask(widget.taskId, cancelToken: request);
      if (!mounted || request.isCancelled) return;
      setState(() {
        _task = task;
        _loadError = null;
      });
    } catch (error) {
      if (!mounted || request.isCancelled) return;
      setState(() {
        if (error is AppException && error.kind == AppExceptionKind.notFound) {
          _task = null;
          _loadError = '任务已不可访问。';
        } else {
          _loadError = '暂时无法获取任务状态，请刷新重试。';
        }
      });
    } finally {
      if (identical(_read, request)) _read = null;
    }
  }

  Future<void> _control(LongTaskAction action, {String? materialId}) async {
    if (_acting || _loadError != null) return;
    _read?.cancel();
    _read = null;
    setState(() {
      _acting = true;
      _controlError = null;
    });
    try {
      final task = await ref
          .read(longTaskApiProvider)
          .controlTask(widget.taskId, action, materialId: materialId);
      if (!mounted) return;
      setState(() => _task = task);
    } catch (error) {
      if (!mounted) return;
      setState(() {
        _controlError = switch (error) {
          AppException(kind: AppExceptionKind.requestInProgress) =>
            '当前任务状态不支持此操作，请查看更新后的状态。',
          _ => '未确认操作结果，请查看更新后的状态。',
        };
      });
    } finally {
      if (mounted) setState(() => _acting = false);
    }
    if (mounted && _controlError != null) await _refresh();
  }

  Future<void> _confirmExclude(LongTaskMaterial material) async {
    final confirmed = await showConfirmActionSheet(
      context,
      title: '排除「${material.title}」？',
      message: '任务继续后，结果只会使用其余材料。',
      actionLabel: '确认排除',
    );
    if (mounted && confirmed) {
      await _control(LongTaskAction.exclude, materialId: material.id);
    }
  }

  Future<void> _confirmCancel() async {
    final confirmed = await showConfirmActionSheet(
      context,
      title: '取消这个任务？',
      message: '取消后会保留任务记录，任务将停止处理。',
      actionLabel: '确认取消',
    );
    if (mounted && confirmed) await _control(LongTaskAction.cancel);
  }

  @override
  Widget build(BuildContext context) {
    final task = _task;
    final error = _loadError;
    return Scaffold(
      appBar: AppBar(
        title: const Text('任务详情'),
        actions: <Widget>[
          IconButton(
            tooltip: '刷新',
            onPressed: _acting ? null : _refresh,
            icon: const Icon(Icons.refresh_rounded),
          ),
        ],
      ),
      body: SafeArea(
        child: switch ((task, error)) {
          (final task?, _) => _buildTask(context, task),
          (_, final error?) => EchoErrorView(message: error, onRetry: _refresh),
          _ => const EchoLoadingView(),
        },
      ),
    );
  }

  Widget _buildTask(BuildContext context, LongTask task) {
    final theme = Theme.of(context);
    final status = task.status;
    final disabled = _acting || _loadError != null;
    final canExcludeMaterial =
        status.canExclude &&
        task.materials.where((item) => item.included).length > 1;
    return RefreshIndicator(
      onRefresh: _refresh,
      child: ListView(
        physics: const AlwaysScrollableScrollPhysics(),
        padding: const EdgeInsets.fromLTRB(20, 12, 20, 24),
        children: <Widget>[
          Text(task.goal, style: theme.textTheme.headlineSmall),
          const SizedBox(height: 12),
          LongTaskProgress(task: task),
          const SizedBox(height: 8),
          Text(
            '更新于 ${longTaskTime(task.updatedAt)}',
            style: theme.textTheme.bodySmall,
          ),
          if (_loadError != null || _controlError != null) ...[
            const SizedBox(height: 8),
            Text(
              _loadError ?? _controlError!,
              style: TextStyle(color: theme.colorScheme.error),
            ),
          ],
          if (_acting) ...[const SizedBox(height: 8), const Text('正在更新任务…')],
          if (status.canCancel) ...[
            const SizedBox(height: 8),
            Wrap(
              spacing: 8,
              runSpacing: 4,
              children: <Widget>[
                if (status.canPause)
                  OutlinedButton.icon(
                    onPressed: disabled
                        ? null
                        : () => _control(LongTaskAction.pause),
                    icon: const Icon(Icons.pause_rounded),
                    label: const Text('暂停'),
                  ),
                if (status.canResume)
                  FilledButton.icon(
                    onPressed: disabled
                        ? null
                        : () => _control(LongTaskAction.resume),
                    icon: const Icon(Icons.play_arrow_rounded),
                    label: Text(status == LongTaskStatus.blocked ? '重试' : '继续'),
                  ),
                TextButton(
                  onPressed: disabled ? null : _confirmCancel,
                  child: const Text('取消任务'),
                ),
              ],
            ),
          ],
          const Divider(height: 32),
          Text('材料范围', style: theme.textTheme.titleMedium),
          for (final material in task.materials)
            ListTile(
              key: ValueKey('long-task-material-${material.id}'),
              contentPadding: EdgeInsets.zero,
              title: Text(material.title),
              subtitle: Text(material.included ? '已纳入' : '已排除'),
              trailing: material.included && canExcludeMaterial
                  ? TextButton(
                      onPressed: disabled
                          ? null
                          : () => _confirmExclude(material),
                      child: const Text('排除'),
                    )
                  : null,
            ),
          if (task.result case final result?) ...<Widget>[
            const Divider(height: 32),
            Text('任务结果', style: theme.textTheme.titleMedium),
            const SizedBox(height: 8),
            SelectableText(result),
          ],
          const Divider(height: 32),
          Text(task.notifyOnCompletion ? '完成时将在聊天提醒' : '完成时只在任务详情显示结果'),
          const SizedBox(height: 4),
          Text(
            '创建于 ${longTaskTime(task.createdAt)}',
            style: theme.textTheme.bodySmall,
          ),
        ],
      ),
    );
  }
}
