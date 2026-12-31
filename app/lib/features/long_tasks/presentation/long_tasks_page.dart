import 'dart:async';

import 'package:echo_app/core/errors/app_exception.dart';
import 'package:echo_app/features/long_tasks/data/long_task.dart';
import 'package:echo_app/features/long_tasks/data/long_task_api.dart';
import 'package:echo_app/features/long_tasks/presentation/create_long_task_page.dart';
import 'package:echo_app/features/long_tasks/presentation/long_task_detail_page.dart';
import 'package:echo_app/features/long_tasks/presentation/long_task_widgets.dart';
import 'package:echo_app/shared/widgets/echo_error_view.dart';
import 'package:echo_app/shared/widgets/echo_loading_view.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

class LongTasksPage extends ConsumerStatefulWidget {
  const LongTasksPage({this.conversationId, super.key});

  final String? conversationId;

  @override
  ConsumerState<LongTasksPage> createState() => _LongTasksPageState();
}

class _LongTasksPageState extends ConsumerState<LongTasksPage> {
  late final Timer _pollTimer;
  List<LongTask>? _tasks;
  bool _fetching = false;
  String? _error;

  @override
  void initState() {
    super.initState();
    unawaited(_refresh());
    _pollTimer = Timer.periodic(longTaskRefreshInterval, (_) {
      if (ModalRoute.of(context)?.isCurrent == true &&
          WidgetsBinding.instance.lifecycleState == AppLifecycleState.resumed &&
          _tasks != null) {
        unawaited(_refresh());
      }
    });
  }

  @override
  void dispose() {
    _pollTimer.cancel();
    super.dispose();
  }

  Future<void> _refresh() async {
    if (_fetching) return;
    _fetching = true;
    try {
      final tasks = await ref.read(longTaskApiProvider).listTasks();
      if (!mounted) return;
      setState(() {
        _tasks = tasks;
        _error = null;
      });
    } catch (error) {
      if (!mounted) return;
      setState(() {
        _error = switch (error) {
          AppException(kind: AppExceptionKind.serviceUnavailable) =>
            '长期任务暂不可用，请稍后重试。',
          _ => '暂时无法加载任务列表，请稍后重试。',
        };
      });
    } finally {
      _fetching = false;
    }
  }

  Future<void> _createTask() async {
    final created = await Navigator.of(context).push<LongTask>(
      MaterialPageRoute(
        builder: (context) =>
            CreateLongTaskPage(conversationId: widget.conversationId),
      ),
    );
    if (!mounted) return;
    if (created != null) {
      await _openTask(created);
    } else {
      await _refresh();
    }
  }

  Future<void> _openTask(LongTask task) async {
    await Navigator.of(context).push<void>(
      MaterialPageRoute(
        builder: (context) => LongTaskDetailPage(taskId: task.id),
      ),
    );
    if (mounted) await _refresh();
  }

  @override
  Widget build(BuildContext context) {
    final tasks = _tasks;
    final error = _error;
    return Scaffold(
      appBar: AppBar(
        title: const Text('长期任务'),
        actions: <Widget>[
          IconButton(
            tooltip: '刷新',
            onPressed: _refresh,
            icon: const Icon(Icons.refresh_rounded),
          ),
        ],
      ),
      body: SafeArea(
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: <Widget>[
            Padding(
              padding: const EdgeInsets.fromLTRB(20, 8, 20, 8),
              child: FilledButton.icon(
                onPressed: _createTask,
                icon: const Icon(Icons.add_rounded),
                label: const Text('新建长期任务'),
              ),
            ),
            Expanded(
              child: switch ((tasks, error)) {
                (final tasks?, _) => _buildTasks(context, tasks),
                (_, final error?) => EchoErrorView(
                  message: error,
                  onRetry: _refresh,
                ),
                _ => const EchoLoadingView(),
              },
            ),
          ],
        ),
      ),
    );
  }

  Widget _buildTasks(BuildContext context, List<LongTask> tasks) {
    final theme = Theme.of(context);
    return RefreshIndicator(
      onRefresh: _refresh,
      child: ListView(
        physics: const AlwaysScrollableScrollPhysics(),
        padding: const EdgeInsets.fromLTRB(20, 4, 20, 24),
        children: <Widget>[
          if (_error case final message?)
            Padding(
              padding: const EdgeInsets.symmetric(vertical: 8),
              child: Text(
                message,
                style: TextStyle(color: theme.colorScheme.error),
              ),
            ),
          if (tasks.isEmpty)
            Padding(
              padding: EdgeInsets.symmetric(vertical: 48),
              child: Column(
                children: <Widget>[
                  Text('还没有长期任务', style: theme.textTheme.titleMedium),
                  const SizedBox(height: 8),
                  const Text(
                    '创建任务后，也可以在聊天里问进度、暂停或继续。',
                    textAlign: TextAlign.center,
                  ),
                ],
              ),
            ),
          for (final task in tasks)
            Card.outlined(
              key: ValueKey('long-task-${task.id}'),
              margin: const EdgeInsets.only(bottom: 12),
              clipBehavior: Clip.antiAlias,
              child: InkWell(
                onTap: () => _openTask(task),
                child: Padding(
                  padding: const EdgeInsets.all(16),
                  child: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: <Widget>[
                      Row(
                        children: <Widget>[
                          Expanded(
                            child: Text(
                              task.goal,
                              maxLines: 2,
                              overflow: TextOverflow.ellipsis,
                              style: theme.textTheme.titleMedium,
                            ),
                          ),
                          const SizedBox(width: 8),
                          const Icon(Icons.chevron_right_rounded),
                        ],
                      ),
                      const SizedBox(height: 8),
                      LongTaskProgress(task: task),
                      const SizedBox(height: 6),
                      Text(
                        '更新于 ${longTaskTime(task.updatedAt)}',
                        style: theme.textTheme.bodySmall,
                      ),
                    ],
                  ),
                ),
              ),
            ),
        ],
      ),
    );
  }
}
