import 'dart:convert';

import 'package:echo_app/core/errors/app_exception.dart';
import 'package:echo_app/features/long_tasks/data/long_task.dart';
import 'package:echo_app/features/long_tasks/data/long_task_api.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:uuid/uuid.dart';

class CreateLongTaskPage extends ConsumerStatefulWidget {
  const CreateLongTaskPage({this.conversationId, super.key});

  final String? conversationId;

  @override
  ConsumerState<CreateLongTaskPage> createState() => _CreateLongTaskPageState();
}

class _CreateLongTaskPageState extends ConsumerState<CreateLongTaskPage> {
  static const _materialCount = 3;

  final _formKey = GlobalKey<FormState>();
  final _goal = TextEditingController();
  final _titles = List.generate(_materialCount, (_) => TextEditingController());
  final _texts = List.generate(_materialCount, (_) => TextEditingController());
  bool _notifyOnCompletion = false;
  bool _submitting = false;
  String? _error;
  String? _lastRequestId;
  String? _lastSubmission;

  @override
  void dispose() {
    for (final controller in [_goal, ..._titles, ..._texts]) {
      controller.dispose();
    }
    super.dispose();
  }

  Future<void> _submit() async {
    if (_submitting) return;
    final invalid = _formKey.currentState!.validateGranularly();
    if (invalid.isNotEmpty) {
      await Scrollable.ensureVisible(
        invalid.first.context,
        duration: const Duration(milliseconds: 200),
        alignment: 0.1,
      );
      return;
    }
    FocusScope.of(context).unfocus();
    setState(() {
      _submitting = true;
      _error = null;
    });

    try {
      final goal = _goal.text.trim();
      final materials = List.generate(
        _materialCount,
        (index) => LongTaskInputMaterial(
          title: _titles[index].text.trim(),
          text: _texts[index].text.trim(),
        ),
      );
      final submission = jsonEncode([
        goal,
        materials.map((material) => material.toJson()).toList(),
        _notifyOnCompletion,
        widget.conversationId,
      ]);
      if (submission != _lastSubmission) {
        _lastSubmission = submission;
        _lastRequestId = const Uuid().v4();
      }
      final task = await ref
          .read(longTaskApiProvider)
          .createTask(
            goal: goal,
            materials: materials,
            notifyOnCompletion: _notifyOnCompletion,
            conversationId: widget.conversationId,
            requestId: _lastRequestId,
          );
      if (mounted) Navigator.of(context).pop(task);
    } catch (error) {
      if (!mounted) return;
      setState(() {
        _submitting = false;
        _error = switch (error) {
          AppException(kind: AppExceptionKind.serviceUnavailable) =>
            '长期任务暂不可用，请稍后再试。',
          AppException(kind: AppExceptionKind.notFound) =>
            '当前会话无法用于创建任务，请返回聊天后重新打开工作台。',
          AppException(kind: AppExceptionKind.validation) =>
            '任务资料未通过校验，请检查目标和三份材料。',
          _ => '未收到创建结果，请先在任务列表确认后再提交。',
        };
      });
    }
  }

  Widget _field({
    required TextEditingController controller,
    required String label,
    required int lengthLimit,
    int lines = 1,
    String? hint,
  }) {
    return TextFormField(
      controller: controller,
      enabled: !_submitting,
      decoration: InputDecoration(labelText: label, hintText: hint),
      minLines: lines,
      maxLines: lines == 1 ? 1 : lines + 2,
      validator: (value) {
        final length = (value ?? '').trim().runes.length;
        if (length == 0) return '请填写$label';
        if (length > lengthLimit) return '$label最多 $lengthLimit 字';
        return null;
      },
    );
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    return PopScope(
      canPop: !_submitting,
      child: Scaffold(
        appBar: AppBar(title: const Text('新建长期任务')),
        body: SafeArea(
          child: SingleChildScrollView(
            keyboardDismissBehavior: ScrollViewKeyboardDismissBehavior.onDrag,
            padding: const EdgeInsets.fromLTRB(20, 12, 20, 24),
            child: Form(
              key: _formKey,
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: <Widget>[
                  _field(
                    controller: _goal,
                    label: '任务目标',
                    lengthLimit: 500,
                    lines: 2,
                    hint: '例如，比较这三份论文的研究动机',
                  ),
                  const SizedBox(height: 20),
                  Text('授权材料', style: theme.textTheme.titleMedium),
                  const SizedBox(height: 4),
                  const Text('请粘贴你授权 Echo 用于此任务的三份文本材料。'),
                  for (var index = 0; index < _materialCount; index++) ...[
                    const SizedBox(height: 12),
                    _field(
                      controller: _titles[index],
                      label: '材料 ${index + 1} 标题',
                      lengthLimit: 200,
                    ),
                    const SizedBox(height: 8),
                    _field(
                      controller: _texts[index],
                      label: '材料 ${index + 1} 正文',
                      lengthLimit: 12000,
                      lines: 3,
                    ),
                  ],
                  const SizedBox(height: 12),
                  SwitchListTile(
                    contentPadding: EdgeInsets.zero,
                    title: const Text('完成时在聊天提醒我'),
                    value: _notifyOnCompletion,
                    onChanged: _submitting
                        ? null
                        : (value) =>
                              setState(() => _notifyOnCompletion = value),
                  ),
                  if (_error case final message?) ...[
                    const SizedBox(height: 8),
                    Text(
                      message,
                      style: TextStyle(color: theme.colorScheme.error),
                    ),
                  ],
                  const SizedBox(height: 12),
                  FilledButton(
                    onPressed: _submitting ? null : _submit,
                    child: Text(_submitting ? '正在创建…' : '创建长期任务'),
                  ),
                ],
              ),
            ),
          ),
        ),
      ),
    );
  }
}
