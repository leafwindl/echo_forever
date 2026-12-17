import 'dart:async';
import 'dart:convert';

import 'package:echo_app/features/chat/data/chat_providers.dart';
import 'package:echo_app/features/chat/data/dto/chat_dtos.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

/// Trusted APP entry for high-risk operations created by the server.
///
/// The card renders only the server-stored operation, effect type and
/// arguments. Confirming or rejecting always goes through the authenticated
/// backend; the client never mints or alters authorization data.
class ConfirmationsPage extends ConsumerStatefulWidget {
  const ConfirmationsPage({super.key});

  @override
  ConsumerState<ConfirmationsPage> createState() => _ConfirmationsPageState();
}

class _ConfirmationsPageState extends ConsumerState<ConfirmationsPage> {
  static const _pollInterval = Duration(seconds: 5);
  List<ChatConfirmationDto> _items = const <ChatConfirmationDto>[];
  final Set<String> _acting = <String>{};
  Timer? _timer;
  bool _loading = true;
  String? _error;

  @override
  void initState() {
    super.initState();
    _load();
    _timer = Timer.periodic(_pollInterval, (_) => _load(silent: true));
  }

  @override
  void dispose() {
    _timer?.cancel();
    super.dispose();
  }

  Future<void> _load({bool silent = false}) async {
    if (!silent) {
      setState(() {
        _loading = true;
        _error = null;
      });
    }
    try {
      final items = await ref.read(chatApiProvider).listConfirmations();
      if (!mounted) return;
      setState(() {
        _items = items;
        _loading = false;
        _error = null;
      });
    } catch (_) {
      if (!mounted) return;
      setState(() {
        _loading = false;
        if (!silent) _error = '加载待确认操作失败，请稍后重试';
      });
    }
  }

  Future<void> _decide(ChatConfirmationDto item, {required bool confirm}) async {
    if (_acting.contains(item.confirmationId)) return;
    setState(() => _acting.add(item.confirmationId));
    try {
      final api = ref.read(chatApiProvider);
      final updated = confirm
          ? await api.confirmOperation(item.confirmationId)
          : await api.rejectOperation(item.confirmationId);
      if (!mounted) return;
      setState(() {
        _items = _items
            .map((existing) =>
                existing.confirmationId == updated.confirmationId
                    ? updated
                    : existing)
            .toList(growable: false);
      });
      final message = confirm
          ? (updated.resultStatus == 'completed'
              ? '已执行指定操作'
              : '执行未完成：${updated.resultError ?? '未知错误'}')
          : '已拒绝，该操作不会执行';
      ScaffoldMessenger.of(context).showSnackBar(SnackBar(content: Text(message)));
    } catch (_) {
      if (mounted) {
        ScaffoldMessenger.of(context).showSnackBar(
          const SnackBar(content: Text('操作未生效：请求被拒绝或已过期，请以服务器状态为准')),
        );
      }
      await _load(silent: true);
    } finally {
      if (mounted) setState(() => _acting.remove(item.confirmationId));
    }
  }

  @override
  Widget build(BuildContext context) {
    final items = _items;
    return Scaffold(
      appBar: AppBar(
        title: const Text('待确认操作'),
        actions: <Widget>[
          IconButton(
            key: const Key('refresh-confirmations-button'),
            tooltip: '刷新',
            onPressed: _loading ? null : _load,
            icon: const Icon(Icons.refresh_rounded),
          ),
        ],
      ),
      body: RefreshIndicator(
        onRefresh: _load,
        child: ListView(
          physics: const AlwaysScrollableScrollPhysics(),
          padding: const EdgeInsets.all(16),
          children: <Widget>[
            if (_loading)
              const Padding(
                padding: EdgeInsets.all(32),
                child: Center(child: CircularProgressIndicator()),
              ),
            if (_error != null)
              Padding(
                padding: const EdgeInsets.only(bottom: 12),
                child: Text(_error!, style: TextStyle(color: Theme.of(context).colorScheme.error)),
              ),
            if (!_loading && _error == null && items.isEmpty)
              const Padding(
                padding: EdgeInsets.symmetric(vertical: 48),
                child: Center(child: Text('暂无待确认操作')),
              ),
            for (final item in items) _ConfirmationCard(
              key: ValueKey<String>('confirmation-${item.confirmationId}'),
              item: item,
              busy: _acting.contains(item.confirmationId),
              onConfirm: item.isPending
                  ? () => _decide(item, confirm: true)
                  : null,
              onReject: item.isPending
                  ? () => _decide(item, confirm: false)
                  : null,
            ),
          ],
        ),
      ),
    );
  }
}

class _ConfirmationCard extends StatelessWidget {
  const _ConfirmationCard({
    super.key,
    required this.item,
    required this.busy,
    required this.onConfirm,
    required this.onReject,
  });

  final ChatConfirmationDto item;
  final bool busy;
  final VoidCallback? onConfirm;
  final VoidCallback? onReject;

  static const _statusLabels = <String, String>{
    'pending': '等待确认',
    'executing': '执行中',
    'confirmed': '已执行',
    'failed': '执行失败',
    'rejected': '已拒绝',
    'expired': '已过期',
  };

  static const _effectLabels = <String, String>{
    'schedule_cancel': '取消日程',
    'schedule_create': '创建日程',
    'reminder_create': '创建提醒',
    'external_send': '对外发送',
    'command_execute': '执行命令',
    'file_write': '写入文件',
    'file_delete': '删除文件',
    'device_control': '控制设备',
  };

  String _formatTime(DateTime? value) {
    if (value == null) return '未知';
    final local = value.toLocal();
    String two(int n) => n.toString().padLeft(2, '0');
    return '${local.year}-${two(local.month)}-${two(local.day)} '
        '${two(local.hour)}:${two(local.minute)}';
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final details = const JsonEncoder.withIndent('  ').convert(item.arguments);
    final statusLabel = _statusLabels[item.status] ?? item.status;
    final effectLabel = _effectLabels[item.effectType] ?? item.effectType;
    return Card(
      margin: const EdgeInsets.only(bottom: 12),
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: <Widget>[
            Row(
              children: <Widget>[
                Expanded(
                  child: Text(
                    effectLabel.isEmpty ? item.toolName : '$effectLabel（${item.toolName}）',
                    style: theme.textTheme.titleMedium,
                  ),
                ),
                Chip(label: Text(statusLabel)),
              ],
            ),
            const SizedBox(height: 8),
            Text('操作类型：${item.effectType}'),
            Text('工具：${item.toolName}'),
            const SizedBox(height: 8),
            Text('具体参数', style: theme.textTheme.labelLarge),
            const SizedBox(height: 4),
            Container(
              width: double.infinity,
              padding: const EdgeInsets.all(12),
              decoration: BoxDecoration(
                color: theme.colorScheme.surfaceContainerHighest,
                borderRadius: BorderRadius.circular(8),
              ),
              child: SelectableText(details, style: theme.textTheme.bodySmall),
            ),
            const SizedBox(height: 8),
            Text('创建：${_formatTime(item.createdAt)}'),
            Text('有效期至：${_formatTime(item.expiresAt)}'),
            if (item.resultStatus != null)
              Text('执行结果：${item.resultStatus}${item.resultError == null ? '' : '（${item.resultError}）'}'),
            if (onConfirm != null || onReject != null) ...<Widget>[
              const SizedBox(height: 12),
              Row(
                mainAxisAlignment: MainAxisAlignment.end,
                children: <Widget>[
                  OutlinedButton(
                    key: ValueKey<String>('reject-${item.confirmationId}'),
                    onPressed: busy ? null : onReject,
                    child: const Text('拒绝'),
                  ),
                  const SizedBox(width: 8),
                  FilledButton(
                    key: ValueKey<String>('confirm-${item.confirmationId}'),
                    onPressed: busy ? null : onConfirm,
                    child: busy
                        ? const SizedBox(
                            width: 16,
                            height: 16,
                            child: CircularProgressIndicator(strokeWidth: 2),
                          )
                        : const Text('确认执行'),
                  ),
                ],
              ),
            ],
          ],
        ),
      ),
    );
  }
}
