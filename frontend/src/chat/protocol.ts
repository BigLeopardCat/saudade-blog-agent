import {createParser, type EventSourceMessage} from 'eventsource-parser';
import type {Work} from './host';

interface TaskInput {
  id: string;
  text: string;
  status: 'queued' | 'applied' | 'not_applied';
  message_id?: number | null;
}
interface Confirmation {
  q: string;
  token: string;
  opts: unknown[];
  exp: number;
  details?: unknown;
  [key: string]: unknown;
}
interface Command {
  kind: 'navigate' | 'effect' | 'darkmode' | 'appearance' | 'article_editor';
  [key: string]: unknown;
}
interface TaskInputs {
  task_id: string;
  ready?: boolean;
  input?: TaskInput;
  inputs?: TaskInput[];
  [key: string]: unknown;
}
interface ClientAction {
  action: 'navigate' | 'theme' | 'effect' | 'scroll' | 'support_feedback' | 'operator_escalation' | 'fishing' | 'tour';
  [key: string]: unknown;
}
interface ApprovalRequestItem {
  call_id?: string;
  tool?: string;
  args?: Record<string, unknown>;
  summary?: string;
}
interface ApprovalRequest {
  kind: 'hitl_approval';
  proposal_id?: string;
  title?: string;
  items: ApprovalRequestItem[];
}
export type ChatEvent =
  | {type: 'text'; data: string; seq?: number}
  | {type: 'error'; data: string; code?: string; traceId?: string; seq?: number}
  | {type: 'progress'; data: string | {text: string; work: Work}; tool?: string; callId?: string; status?: string; phase?: 'running' | 'done' | 'error'; seq?: number}
  | {type: 'done' | 'accepted'; data: {traceId?: string}; seq?: number}
  | {type: 'text_reset' | 'cancelled'; data: Record<string, never>; seq?: number}
  | {type: 'confirmation'; data: Confirmation; seq?: number}
  | {type: 'command'; data: Command; seq?: number}
  | {type: 'client_action'; data: ClientAction; seq?: number}
  | {type: 'approval_request'; data: ApprovalRequest; seq?: number}
  | {type: 'task_input'; data: TaskInputs; seq?: number};
export interface ImageJobEvent {
  id: string;
  status: 'generating' | 'saving' | 'review' | 'accepted' | 'failed' | 'unknown'
    | 'rejected' | 'expired' | 'pending';
  eventVersion: string;
}

const object = (data: unknown): data is Record<string, unknown> =>
  data !== null && typeof data === 'object' && !Array.isArray(data);
const taskInput = (data: unknown): data is TaskInput => object(data)
  && typeof data.id === 'string' && !!data.id && typeof data.text === 'string'
  && ['queued', 'applied', 'not_applied'].includes(String(data.status))
  && (data.message_id == null || Number.isInteger(data.message_id));

const TOOL_LABELS: Record<string, string> = {
  search_articles: '检索站内文章',
  read_article: '阅读文章内容',
  browse_site: '查看站点信息',
  page_action: '执行页面操作',
  my_inbox: '查看站内消息',
  my_activity: '查看个人动态',
  my_action: '执行个人操作',
  my_support: '处理客服与工单',
  request_operator_decision: '向运营官发起异步协作',
  my_delete_notifications: '删除站内通知',
  my_delete_messages: '删除站内信',
  ops_memory: '读写运营备忘',
  admin_overview: '获取站点概览',
  admin_diagnostics: '读取站点诊断',
  admin_report: '生成运营报表',
  admin_list: '查询后台列表',
  admin_manage_article: '管理文章状态',
  admin_edit_article: '编辑文章内容',
  admin_manage_talk: '管理说说',
  admin_moderate: '处理内容审核',
  admin_manage_taxonomy: '管理分类标签',
  admin_publish_announcement: '发布全站公告',
  admin_reply_comment: '公开回复评论',
  admin_delete_records: '永久删除记录',
  admin_sanction_account: '调整账号风控',
  admin_manage_todo: '管理待办事项',
  admin_manage_account: '管理用户账号',
  admin_manage_gallery: '管理图库相册',
  admin_image_generation: '管理 AI 生图任务',
  generate_image: '调用 AI 生图',
  manage_schedule: '管理定时任务',
  schedule_action: '创建定时执行动作',
  cancel_schedule: '取消定时任务',
  iot_list_devices: '查询物联网设备',
  iot_device_telemetry: '读取设备遥测',
  iot_oled_display: '更新设备 OLED 显示',
  iot_send_command: '下发设备控制指令',
};
const toolLabel = (name: string): string => TOOL_LABELS[name] || name;

export function decode({event, data, id}: Pick<EventSourceMessage, 'event' | 'data'> & {id?: string}): ChatEvent {
  const parsedSeq = id && /^\d+$/.test(id.trim()) ? Number(id.trim()) : undefined;
  const attach = <T extends ChatEvent>(ev: T): T => (parsedSeq ? {...ev, seq: parsedSeq} : ev);
  let value: unknown;
  try { value = JSON.parse(data); }
  catch { throw new Error('聊天事件格式不正确，请稍后重试'); }
  if (event === 'accepted' && object(value)) {
    const traceId = typeof value.trace_id === 'string' && value.trace_id ? value.trace_id : undefined;
    return attach({type: 'accepted', data: traceId ? {traceId} : {}});
  }
  if (event === 'cancelled' && object(value)) {
    return attach({type: 'cancelled', data: {}});
  }
  if (event === 'text' || event === 'error') {
    if (typeof value === 'string') return attach({type: event, data: value});
    if (event === 'error' && object(value) && typeof value.message === 'string' && value.message) {
      const code = typeof value.code === 'string' && value.code ? value.code : undefined;
      const traceId = typeof value.trace_id === 'string' && value.trace_id ? value.trace_id : undefined;
      return attach({
        type: 'error',
        data: value.message,
        ...(code ? {code} : {}),
        ...(traceId ? {traceId} : {}),
      });
    }
  }
  if (event === 'token' && object(value) && typeof value.text === 'string') {
    return attach({type: 'text', data: value.text});
  }
  if (event === 'tool_start' && object(value) && typeof value.tool === 'string' && value.tool) {
    const callId = typeof value.call_id === 'string' && value.call_id ? value.call_id : undefined;
    return attach({
      type: 'progress',
      data: `正在${toolLabel(value.tool)}…`,
      tool: value.tool,
      ...(callId ? {callId} : {}),
      phase: 'running',
    });
  }
  if (event === 'tool_end' && object(value) && typeof value.tool === 'string' && typeof value.status === 'string') {
    const label = toolLabel(value.tool);
    const callId = typeof value.call_id === 'string' && value.call_id ? value.call_id : undefined;
    return attach({
      type: 'progress',
      data: `${value.status === 'error' ? '执行失败' : '已完成'}：${label}`,
      tool: value.tool,
      ...(callId ? {callId} : {}),
      status: value.status,
      phase: value.status === 'error' ? 'error' : 'done',
    });
  }
  if (event === 'client_action' && object(value)
      && ['navigate', 'theme', 'effect', 'scroll', 'support_feedback', 'operator_escalation', 'fishing', 'tour'].includes(String(value.action))) {
    return attach({type: 'client_action', data: value as ClientAction});
  }
  if (event === 'approval_request' && object(value) && value.kind === 'hitl_approval'
      && Array.isArray(value.items)) {
    return attach({type: 'approval_request', data: value as unknown as ApprovalRequest});
  }
  if (event === 'progress') {
    if (typeof value === 'string') return attach({type: event, data: value});
    if (object(value) && typeof value.text === 'string'
        && value.text.length > 0 && value.text.length <= 300
        && globalThis.__waifuWorkProgress?.valid(value.work)) {
      return attach({type: event, data: value as {text: string; work: Work}});
    }
  }
  if (event === 'text_reset' && object(value) && Object.keys(value).length === 0) {
    return attach({type: event, data: {}});
  }
  if (event === 'done' && object(value)) {
    const keys = Object.keys(value);
    const valid = keys.every(
      key => (key === 'reply' && typeof value.reply === 'string')
        || (key === 'trace_id' && typeof value.trace_id === 'string'),
    );
    if (valid) {
      const traceId = typeof value.trace_id === 'string' && value.trace_id ? value.trace_id : undefined;
      return attach({type: 'done', data: traceId ? {traceId} : {}});
    }
  }
  if (event === 'confirmation' && object(value)
      && typeof value.q === 'string' && value.q && typeof value.token === 'string' && value.token
      && (value.details === undefined || globalThis.__waifuConfirmationContent?.valid(value.details))
      && Array.isArray(value.opts) && Number.isFinite(value.exp)) {
    return attach({type: event, data: value as Confirmation});
  }
  if (event === 'command' && object(value)
      && ['navigate', 'effect', 'darkmode', 'appearance', 'article_editor'].includes(String(value.kind))) {
    return attach({type: event, data: value as unknown as Command});
  }
  if (event === 'task_input' && object(value) && typeof value.task_id === 'string'
      && (typeof value.ready === 'boolean' || taskInput(value.input) || Array.isArray(value.inputs))
      && (value.input === undefined || taskInput(value.input))
      && (value.inputs === undefined || (Array.isArray(value.inputs) && value.inputs.length <= 8
        && value.inputs.every(taskInput)))) {
    return attach({type: event, data: value as unknown as TaskInputs});
  }
  throw new Error('无法识别的聊天事件，请刷新页面后重试');
}

export function createStream(onEvent: (event: ChatEvent) => void) {
  let terminal = false;
  const parser = createParser({
    maxBufferSize: 1024 * 1024,
    onError() { throw new Error('聊天事件格式不正确，请稍后重试'); },
    onEvent(event) {
      if (terminal) throw new Error('聊天结束后收到额外事件');
      const message = decode(event);
      terminal = message.type === 'done' || message.type === 'error'
        || message.type === 'approval_request' || message.type === 'cancelled';
      onEvent(message);
    },
  });
  return {
    feed: (text: string) => parser.feed(text),
    finish() {
      if (!terminal) throw new Error('与 Agent 的连接中断，回复可能不完整');
    },
  };
}

export function createImageStream(onEvent: (event: ImageJobEvent) => void) {
  return createParser({
    maxBufferSize: 256 * 1024,
    onEvent({event, data}) {
      if (event !== 'image_job') return;
      const job: unknown = JSON.parse(data);
      if (!object(job) || !/^[0-9a-f-]{36}$/.test(String(job.id))
          || !/^[0-9a-f]{64}$/.test(String(job.eventVersion))
          || !['generating', 'saving', 'review', 'accepted', 'failed', 'unknown',
            'rejected', 'expired', 'pending'].includes(String(job.status))) {
        throw new Error('Invalid image job');
      }
      onEvent({id: String(job.id), status: job.status as ImageJobEvent['status'],
        eventVersion: String(job.eventVersion)});
    },
  });
}

globalThis.__waifuChatProtocol = {createStream, decode, createImageStream};
