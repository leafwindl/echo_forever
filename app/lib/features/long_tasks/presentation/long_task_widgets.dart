import 'package:echo_app/features/long_tasks/data/long_task.dart';
import 'package:flutter/material.dart';

const longTaskRefreshInterval = Duration(seconds: 5);

String longTaskTime(DateTime value) {
  final local = value.toLocal();
  String twoDigits(int value) => value.toString().padLeft(2, '0');
  return '${local.year}-${twoDigits(local.month)}-${twoDigits(local.day)} '
      '${twoDigits(local.hour)}:${twoDigits(local.minute)}';
}

class LongTaskProgress extends StatelessWidget {
  const LongTaskProgress({required this.task, super.key});

  final LongTask task;

  @override
  Widget build(BuildContext context) {
    final label = switch (task.status) {
      LongTaskStatus.queued => '排队中',
      LongTaskStatus.running => '进行中',
      LongTaskStatus.pausing => '正在暂停',
      LongTaskStatus.paused => '已暂停',
      LongTaskStatus.completed => '已完成',
      LongTaskStatus.cancelled => '已取消',
      LongTaskStatus.blocked => '任务受阻',
      LongTaskStatus.expired => '已过期',
      LongTaskStatus.unknown => '状态未知',
    };
    final theme = Theme.of(context);
    final progress = '已处理 ${task.completed}/${task.total} 份材料';
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: <Widget>[
        Wrap(
          spacing: 12,
          runSpacing: 4,
          crossAxisAlignment: WrapCrossAlignment.center,
          children: <Widget>[
            Text(
              label,
              style: theme.textTheme.labelLarge?.copyWith(
                color: task.status == LongTaskStatus.blocked
                    ? theme.colorScheme.error
                    : theme.colorScheme.primary,
              ),
            ),
            if (task.total > 0)
              Text(progress, style: theme.textTheme.bodySmall),
          ],
        ),
        if (task.total > 0) ...<Widget>[
          const SizedBox(height: 8),
          ExcludeSemantics(
            child: LinearProgressIndicator(
              value: (task.completed / task.total).clamp(0.0, 1.0),
              borderRadius: BorderRadius.circular(4),
            ),
          ),
        ],
      ],
    );
  }
}
