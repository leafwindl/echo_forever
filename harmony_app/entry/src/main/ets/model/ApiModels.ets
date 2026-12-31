export interface AuthSession {
  userId: string;
  accessToken: string;
  refreshToken: string;
  tokenType: string;
  accessExpiresAt: string;
  refreshExpiresAt: string;
  deviceId: string;
  isNewUser: boolean;
}

export interface ChatConfirmation {
  confirmation_id: string;
  status: string;
  tool_name: string;
  arguments: Record<string, Object>;
  effect_type: string;
  expires_at: string;
  result_status?: string | null;
}

export type LongTaskStatus = 'queued' | 'running' | 'pausing' | 'paused' | 'completed' | 'cancelled' | 'blocked' | 'expired';
export type LongTaskAction = 'pause' | 'exclude' | 'resume' | 'cancel';

export interface LongTaskMaterialInput {
  title: string;
  text: string;
}

export interface LongTaskMaterial {
  material_id: string;
  title: string;
  included: boolean;
}

export interface LongTaskProgress {
  completed: number;
  total: number;
}

export interface LongTask {
  task_id: string;
  goal: string;
  status: LongTaskStatus;
  materials: LongTaskMaterial[];
  progress: LongTaskProgress;
  result: string | null;
  notify_on_completion: boolean;
  created_at: string;
  updated_at: string;
}

export interface LongTaskList {
  items: LongTask[];
}

export interface ApiErrorInfo {
  status: number;
  code: string;
  detail: string;
  requestId: string;
}

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly detail: string;
  readonly requestId: string;

  constructor(info: ApiErrorInfo) {
    super(info.detail || `HTTP ${info.status}`);
    this.name = 'ApiError';
    this.status = info.status;
    this.code = info.code;
    this.detail = info.detail;
    this.requestId = info.requestId;
  }
}

export interface PersonaProfile {
  preferredName: string;
  replyStyle: string;
  replyLength: string;
  supportMode: string;
  proactivity: string;
  avoidTopics: string[];
  aboutUser: string;
  relationshipPace: string;
  affectionStyle: string;
  enabled: boolean;
  onboardingCompleted: boolean;
}

export interface RelationshipState {
  stage: string;
  stageLabel: string;
  interactionTurns: number;
  activeDays: number;
  affectionPermission: string;
  schemaVersion: number;
  createdAt?: string;
  updatedAt?: string;
}

export interface ChatMessage {
  id: number;
  messageType: string;
  role: string;
  content: string;
  createdAt: string;
  agentTurnId?: string;
  inReplyToMessageId?: number;
  replyGroupId?: string;
  sequenceInGroup?: number;
  clientMessageId?: string;
  status?: string;
  sources?: Array<Record<string, Object>>;
  stickerUrl?: string;
}

export interface EchoDevice {
  deviceId: string;
  displayName: string;
  firmwareVersion: string;
  status: string;
  lastSeenAt?: string;
  wifiSsid?: string;
}

export interface DailyLetter {
  letterId: string;
  localDate: string;
  timezone: string;
  title: string;
  body: string;
  mood: string;
  isRead: boolean;
  imageUrl: string;
  publishAt?: string;
}

export interface MemoryRecord {
  memoryId: string;
  memoryType: string;
  content: string;
  sourceMessageId?: number;
  confidence: number;
  status: string;
  importance: number;
  createdAt?: string;
  updatedAt?: string;
  expiresAt?: string;
}

export interface MemoryListResult {
  memories: MemoryRecord[];
  count: number;
}

export interface StickerItem {
  stickerId: string;
  imageUrl: string;
  ownerType: string;
  description: string;
  tags: string[];
  source: string;
}

export interface ChatSchedule {
  scheduleId: string;
  createdBy: string;
  status: string;
  scheduleType: string;
  intent: string;
  userVisibleLabel: string;
  timezone: string;
  nextRunAt: string;
  recurrenceRule: Record<string, Object>;
  runCount: number;
  maxRuns?: number;
  lastRunAt?: string;
  createdAt?: string;
  updatedAt?: string;
}

export interface PresenceThought {
  thoughtId: string;
  text: string;
  salience: number;
  shareable: boolean;
  actionIntent: string;
  createdAt: string;
}

export interface PresenceSnapshot {
  status: string;
  enabled: boolean;
  lastUserMessageAt?: string;
  lastTickAt?: string;
  lastThoughtAt?: string;
  thoughtsUsed: number;
  dailyThoughtBudget: number;
  lastDecision: string;
  lastDecisionReason: string;
  outreachSentCount: number;
  outreachRepliedCount: number;
  responseRate: number;
  outreachDownshiftUntil?: string;
  thoughts: PresenceThought[];
}

export interface ProactiveChatPreferences {
  enabled: boolean;
  allowEchoScheduling: boolean;
  allowSpontaneousChat: boolean;
  timezone: string;
  quietStart: string;
  quietEnd: string;
  explicitReminderQuietPolicy: string;
  notificationPreview: boolean;
  pausedUntil?: string;
  pauseIndefinite: boolean;
}
