import type {
  ApiErrorResponse,
  ChangeDetail,
  CollectionSummaryResponse,
  DocumentComparisonResponse,
  DocumentSummary,
  ErrorDetail,
  ModifierStageResponse,
  ModifierSummary,
  ResidualProposalDetail,
  RunStatus,
} from "../shared/api.js";

export class ReviewerApiError extends Error {
  readonly code: string;

  constructor(code: string, message: string) {
    super(message);
    this.name = "ReviewerApiError";
    this.code = code;
  }
}

type JsonRecord = Record<string, unknown>;

function invalid(label: string): never {
  throw new ReviewerApiError("invalid_response", `本地服务返回的 ${label} 格式不正确。`);
}

function record(value: unknown, label: string): JsonRecord {
  if (typeof value !== "object" || value === null || Array.isArray(value)) {
    return invalid(label);
  }
  return value as JsonRecord;
}

function array(value: unknown, label: string): unknown[] {
  if (!Array.isArray(value)) {
    return invalid(label);
  }
  return value;
}

function string(value: unknown, label: string): string {
  if (typeof value !== "string") {
    return invalid(label);
  }
  return value;
}

function nullableString(value: unknown, label: string): string | null {
  return value === null ? null : string(value, label);
}

function integer(value: unknown, label: string, minimum = 0): number {
  if (!Number.isSafeInteger(value) || (value as number) < minimum) {
    return invalid(label);
  }
  return value as number;
}

function boolean(value: unknown, label: string): boolean {
  if (typeof value !== "boolean") {
    return invalid(label);
  }
  return value;
}

function hash(value: unknown, label: string): string {
  const digest = string(value, label);
  if (!/^[0-9a-f]{64}$/.test(digest)) {
    return invalid(label);
  }
  return digest;
}

function status(value: unknown): RunStatus {
  if (value !== "success" && value !== "failed" && value !== "unstable") {
    return invalid("status");
  }
  return value;
}

function documentSummary(value: unknown): DocumentSummary {
  const item = record(value, "document summary");
  const runStatus = status(item.status);
  const currentKind = item.current_kind;
  if (currentKind !== "success_output" && currentKind !== "partial_output") {
    return invalid("current_kind");
  }
  if ((runStatus === "success") !== (currentKind === "success_output")) {
    return invalid("document status/current_kind");
  }
  return {
    document_id: string(item.document_id, "document_id"),
    source_label: string(item.source_label, "source_label"),
    status: runStatus,
    current_kind: currentKind,
    input_sha256: hash(item.input_sha256, "input_sha256"),
    current_sha256: hash(item.current_sha256, "current_sha256"),
    modifier_count: integer(item.modifier_count, "modifier_count"),
    completed_stage_count: integer(item.completed_stage_count, "completed_stage_count"),
    change_count: integer(item.change_count, "change_count"),
    error_count: integer(item.error_count, "error_count"),
    residual_proposal_count: integer(item.residual_proposal_count, "residual_proposal_count"),
  };
}

function modifier(value: unknown): ModifierSummary {
  const item = record(value, "modifier");
  return {
    modifier_position: integer(item.modifier_position, "modifier_position"),
    modifier_id: string(item.modifier_id, "modifier_id"),
    modifier_version: string(item.modifier_version, "modifier_version"),
    parameters: item.parameters,
    applicability: string(item.applicability, "applicability"),
    change_count: integer(item.change_count, "modifier change_count"),
    stage_available: boolean(item.stage_available, "stage_available"),
  };
}

function range(value: unknown, label: string): { start: number; end: number } {
  const item = record(value, label);
  const start = integer(item.start, `${label}.start`);
  const end = integer(item.end, `${label}.end`);
  if (end < start) {
    return invalid(label);
  }
  return { start, end };
}

function change(value: unknown): ChangeDetail {
  const item = record(value, "change");
  const location = record(item.location, "change location");
  return {
    modifier_position: integer(item.modifier_position, "change modifier_position"),
    modifier_id: string(item.modifier_id, "change modifier_id"),
    modifier_version: string(item.modifier_version, "change modifier_version"),
    proposal_index: integer(item.proposal_index, "proposal_index"),
    edit_index: integer(item.edit_index, "edit_index"),
    reason: string(item.reason, "reason"),
    location: {
      line: integer(location.line, "location.line", 1),
      column: integer(location.column, "location.column", 1),
    },
    span: range(item.span, "span"),
    editor_range: range(item.editor_range, "editor_range"),
    before: string(item.before, "before"),
    after: string(item.after, "after"),
    before_sha256: hash(item.before_sha256, "before_sha256"),
    after_sha256: hash(item.after_sha256, "after_sha256"),
  };
}

function runError(value: unknown): ErrorDetail {
  const item = record(value, "run error");
  return {
    code: string(item.code, "error code"),
    stage: string(item.stage, "error stage"),
    modifier_position: integer(item.modifier_position, "error modifier_position"),
    modifier_id: string(item.modifier_id, "error modifier_id"),
    modifier_version: string(item.modifier_version, "error modifier_version"),
    diagnostic_type: string(item.diagnostic_type, "diagnostic_type"),
    message: string(item.message, "error message"),
  };
}

function residual(value: unknown): ResidualProposalDetail {
  const item = record(value, "residual proposal");
  return {
    modifier_position: integer(item.modifier_position, "residual modifier_position"),
    modifier_id: string(item.modifier_id, "residual modifier_id"),
    modifier_version: string(item.modifier_version, "residual modifier_version"),
    proposal_index: integer(item.proposal_index, "residual proposal_index"),
    snapshot_sha256: hash(item.snapshot_sha256, "residual snapshot_sha256"),
    reason: string(item.reason, "residual reason"),
    edits: array(item.edits, "residual edits"),
  };
}

function parseCollection(value: unknown): CollectionSummaryResponse {
  const payload = record(value, "collection response");
  if (payload.schema_version !== 1) {
    return invalid("collection schema_version");
  }
  const collection = record(payload.collection, "collection");
  const summary = record(payload.summary, "summary");
  return {
    schema_version: 1,
    collection: {
      label: string(collection.label, "collection label"),
      status: status(collection.status),
    },
    documents: array(payload.documents, "documents").map(documentSummary),
    summary: {
      document_count: integer(summary.document_count, "document_count"),
      success_count: integer(summary.success_count, "success_count"),
      failed_count: integer(summary.failed_count, "failed_count"),
      unstable_count: integer(summary.unstable_count, "unstable_count"),
      change_count: integer(summary.change_count, "change_count"),
    },
  };
}

function parseDocument(value: unknown): DocumentComparisonResponse {
  const payload = record(value, "document response");
  if (payload.schema_version !== 1) {
    return invalid("document schema_version");
  }
  return {
    schema_version: 1,
    document: documentSummary(payload.document),
    modifiers: array(payload.modifiers, "modifiers").map(modifier),
    input_markdown: string(payload.input_markdown, "input_markdown"),
    current_markdown: nullableString(payload.current_markdown, "current_markdown"),
    changes: array(payload.changes, "changes").map(change),
    errors: array(payload.errors, "errors").map(runError),
    residual_proposals: array(payload.residual_proposals, "residual_proposals").map(residual),
  };
}

function parseStage(value: unknown): ModifierStageResponse {
  const payload = record(value, "modifier stage response");
  if (payload.schema_version !== 1) {
    return invalid("modifier stage schema_version");
  }
  return {
    schema_version: 1,
    document_id: string(payload.document_id, "document_id"),
    modifier: modifier(payload.modifier),
    before_sha256: hash(payload.before_sha256, "before_sha256"),
    after_sha256: hash(payload.after_sha256, "after_sha256"),
    before_markdown: string(payload.before_markdown, "before_markdown"),
    after_markdown: string(payload.after_markdown, "after_markdown"),
    changes: array(payload.changes, "changes").map(change),
  };
}

async function getJson<T>(
  pathname: string,
  parse: (payload: unknown) => T,
  signal?: AbortSignal,
): Promise<T> {
  const response = await fetch(pathname, {
    method: "GET",
    cache: "no-store",
    credentials: "same-origin",
    signal,
  });
  const payload: unknown = await response.json();
  if (!response.ok) {
    const errorPayload = payload as Partial<ApiErrorResponse>;
    throw new ReviewerApiError(
      errorPayload.error?.code ?? "request_failed",
      errorPayload.error?.message ?? `请求失败（HTTP ${response.status}）。`,
    );
  }
  return parse(payload);
}

export function fetchCollection(signal?: AbortSignal): Promise<CollectionSummaryResponse> {
  return getJson("/api/v1/collection", parseCollection, signal);
}

export function fetchDocument(
  documentId: string,
  signal?: AbortSignal,
): Promise<DocumentComparisonResponse> {
  return getJson(`/api/v1/documents/${encodeURIComponent(documentId)}`, parseDocument, signal);
}

export function fetchModifierStage(
  documentId: string,
  modifierPosition: number,
  signal?: AbortSignal,
): Promise<ModifierStageResponse> {
  return getJson(
    `/api/v1/documents/${encodeURIComponent(documentId)}/modifiers/${modifierPosition}`,
    parseStage,
    signal,
  );
}
