enum LongTaskStatus {
  queued,
  running,
  pausing,
  paused,
  completed,
  cancelled,
  blocked,
  expired,
  unknown;

  static LongTaskStatus fromJson(String status) =>
      values.firstWhere((value) => value.name == status, orElse: () => unknown);

  bool get canPause => this == queued || this == running;
  bool get canExclude => this == pausing || this == paused;
  bool get canResume => this == paused || this == blocked;
  bool get canCancel => canPause || canExclude || this == blocked;
}

enum LongTaskAction { pause, exclude, resume, cancel }

class LongTaskInputMaterial {
  const LongTaskInputMaterial({required this.title, required this.text});

  final String title;
  final String text;

  Map<String, dynamic> toJson() => {'title': title, 'text': text};
}

class LongTaskMaterial {
  const LongTaskMaterial({
    required this.id,
    required this.title,
    required this.included,
  });

  factory LongTaskMaterial.fromJson(Map<String, dynamic> json) {
    return LongTaskMaterial(
      id: json['material_id'] as String,
      title: json['title'] as String,
      included: json['included'] as bool,
    );
  }

  final String id;
  final String title;
  final bool included;
}

class LongTask {
  const LongTask({
    required this.id,
    required this.goal,
    required this.status,
    required this.materials,
    required this.completed,
    required this.total,
    required this.result,
    required this.notifyOnCompletion,
    required this.createdAt,
    required this.updatedAt,
  });

  factory LongTask.fromJson(Map<String, dynamic> json) {
    final progress = json['progress'] as Map<String, dynamic>;
    return LongTask(
      id: json['task_id'] as String,
      goal: json['goal'] as String,
      status: LongTaskStatus.fromJson(json['status'] as String),
      materials: (json['materials'] as List<dynamic>)
          .cast<Map<String, dynamic>>()
          .map(LongTaskMaterial.fromJson)
          .toList(growable: false),
      completed: progress['completed'] as int,
      total: progress['total'] as int,
      result: json['result'] as String?,
      notifyOnCompletion: json['notify_on_completion'] as bool,
      createdAt: DateTime.parse(json['created_at'] as String),
      updatedAt: DateTime.parse(json['updated_at'] as String),
    );
  }

  final String id;
  final String goal;
  final LongTaskStatus status;
  final List<LongTaskMaterial> materials;
  final int completed;
  final int total;
  final String? result;
  final bool notifyOnCompletion;
  final DateTime createdAt;
  final DateTime updatedAt;
}
