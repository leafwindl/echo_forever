import 'package:echo_app/features/chat/domain/chat_message.dart';

int revealDelayMs(ChatMessage message, DateTime now) {
  final created = message.createdAt;
  if (message.sender != ChatMessageSender.assistant ||
      message.replyGroupId.isEmpty ||
      message.sequenceInGroup <= 0 ||
      created == null ||
      now.difference(created).inMilliseconds.abs() > 10000) {
    return 0;
  }
  if (message.sticker != null) return 400;
  final length = message.content.replaceAll(RegExp(r'\s'), '').runes.length;
  return (450 + 65 * length).clamp(0, 2500);
}
