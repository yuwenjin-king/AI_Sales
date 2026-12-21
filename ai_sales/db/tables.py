"""SQLAlchemy Core schema definitions (30 tables + high-frequency composite indexes)."""

from __future__ import annotations

from sqlalchemy import (
    CheckConstraint,
    Column,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    func,
    text,
)

from ai_sales.db.types import PK_INT, TZDateTime

metadata = MetaData()

workspace = Table(
    "workspace",
    metadata,
    Column("id", PK_INT, primary_key=True, autoincrement=True),
    Column("name", String(120), nullable=False),
    Column("agent", String(60), nullable=False, server_default="销售跟进专员"),
    Column("tone", String(20), nullable=False, server_default="专业"),
    Column("enabled", Integer, nullable=False, server_default="1"),
    Column("model", String(160), nullable=False, server_default=""),
    Column("revision", Integer, nullable=False, server_default="1"),
    Column("timezone", String(64), nullable=False, server_default="Asia/Shanghai"),
    Column("monthly_token_limit", PK_INT, nullable=False, server_default="0"),
    Column("prompt_version", String(32), nullable=False, server_default="v1"),
    Column("previous_model", String(160), nullable=False, server_default=""),
    Column("previous_prompt_version", String(32), nullable=False, server_default=""),
)

member = Table(
    "member",
    metadata,
    Column("id", PK_INT, primary_key=True, autoincrement=True),
    Column("tenant_id", PK_INT, ForeignKey("workspace.id"), nullable=False),
    Column("email", String(255), nullable=False, unique=True),
    Column("name", String(80), nullable=False),
    Column("password_hash", Text, nullable=False),
    Column("role", String(20), nullable=False),
    Column("team", String(80), nullable=False),
    Column("active", Integer, nullable=False, server_default="1"),
    Column("epoch", Integer, nullable=False, server_default="1"),
    CheckConstraint("role IN ('admin','sales','manager')", name="ck_member_role"),
)
Index("ix_member_tenant_active", member.c.tenant_id, member.c.active)

operator = Table(
    "operator",
    metadata,
    Column("member_id", PK_INT, ForeignKey("member.id"), primary_key=True),
)

customer = Table(
    "customer",
    metadata,
    Column("id", PK_INT, primary_key=True, autoincrement=True),
    Column("tenant_id", PK_INT, ForeignKey("workspace.id"), nullable=False),
    Column("owner", String(255), nullable=False),
    Column("company", String(200), nullable=False),
    Column("contact", String(120), nullable=False),
    Column("email", String(255), nullable=False),
    Column("due", String(10), nullable=True),
    Column("note", Text, nullable=False),
    Column("blocked", Integer, nullable=False, server_default="0"),
    UniqueConstraint("tenant_id", "email", name="uq_customer_tenant_email"),
    UniqueConstraint("tenant_id", "id", name="uq_customer_tenant_id"),
)
Index("ix_customer_tenant_owner_due", customer.c.tenant_id, customer.c.owner, customer.c.due)
Index(
    "ix_customer_tenant_owner_active_due",
    customer.c.tenant_id,
    customer.c.owner,
    customer.c.blocked,
    customer.c.due,
    customer.c.id,
)

task = Table(
    "task",
    metadata,
    Column("id", PK_INT, primary_key=True, autoincrement=True),
    Column("tenant_id", PK_INT, nullable=False),
    Column("customer_id", PK_INT, nullable=False),
    Column("subject", Text, nullable=False),
    Column("body", Text, nullable=False),
    Column("version", Integer, nullable=False, server_default="1"),
    Column("state", String(20), nullable=False),
    Column("model_assisted", Integer, nullable=False, server_default="0"),
    ForeignKeyConstraint(
        ["tenant_id", "customer_id"],
        ["customer.tenant_id", "customer.id"],
        name="fk_task_customer",
    ),
    UniqueConstraint("tenant_id", "id", name="uq_task_tenant_id"),
    CheckConstraint("state IN ('pending','cancelled','simulated','approved')", name="ck_task_state"),
)
Index(
    "one_pending",
    task.c.tenant_id,
    task.c.customer_id,
    unique=True,
    sqlite_where=text("state = 'pending'"),
    postgresql_where=text("state = 'pending'"),
)
Index("ix_task_tenant_state", task.c.tenant_id, task.c.state)
Index(
    "ix_task_tenant_state_cid_id",
    task.c.tenant_id,
    task.c.state,
    task.c.customer_id,
    task.c.id,
)

message = Table(
    "message",
    metadata,
    Column("id", PK_INT, primary_key=True, autoincrement=True),
    Column("tenant_id", PK_INT, nullable=False),
    Column("task_id", PK_INT, nullable=False, unique=True),
    Column("customer_id", PK_INT, nullable=True),
    Column("approver", String(255), nullable=False),
    Column("approver_id", PK_INT, nullable=True),
    Column("recipient", String(255), nullable=False),
    Column("channel", String(16), nullable=False, server_default="email"),
    Column("sender", String(255), nullable=False, server_default=""),
    Column("sender_config_revision", Integer, nullable=False, server_default="1"),
    Column("subject", Text, nullable=False),
    Column("body", Text, nullable=False),
    Column("subject_digest", String(64), nullable=False, server_default=""),
    Column("body_digest", String(64), nullable=False, server_default=""),
    Column("content_digest", String(64), nullable=False, server_default=""),
    Column("version", Integer, nullable=False),
    Column("approved_at", TZDateTime(), nullable=False),
    Column("invalidated_at", TZDateTime(), nullable=True),
    Column("invalidation_reason", String(120), nullable=False, server_default=""),
    Column("approved_feedback_id", PK_INT, nullable=True),
    Column("hold_override_reason", String(200), nullable=False, server_default=""),
    Column("model_assisted", Integer, nullable=False, server_default="0"),
    ForeignKeyConstraint(
        ["tenant_id", "task_id"],
        ["task.tenant_id", "task.id"],
        name="fk_message_task",
    ),
    UniqueConstraint("tenant_id", "task_id", "version", name="uq_message_task_version"),
)
Index("ix_message_tenant_approver_id", message.c.tenant_id, message.c.approver, message.c.id)
Index("ix_message_tenant_approved_at", message.c.tenant_id, message.c.approved_at)

insight = Table(
    "insight",
    metadata,
    Column("task_id", PK_INT, ForeignKey("task.id"), primary_key=True),
    Column("source", String(160), nullable=False),
    Column("summary", Text, nullable=False),
    Column("recommendation", Text, nullable=False),
)

flow = Table(
    "flow",
    metadata,
    Column("tenant_id", PK_INT, ForeignKey("workspace.id"), primary_key=True),
    Column("scheduled", Integer, nullable=False, server_default="0"),
    Column("at_time", String(5), nullable=False, server_default="09:00"),
    Column("gap", Integer, nullable=False, server_default="7"),
    Column("live", Integer, nullable=False, server_default="0"),
    CheckConstraint("gap BETWEEN 1 AND 90", name="ck_flow_gap"),
)

run = Table(
    "run",
    metadata,
    Column("tenant_id", PK_INT, ForeignKey("workspace.id"), primary_key=True),
    Column("day", String(10), primary_key=True),
    Column("started", String(16), nullable=True),
    Column("created", Integer, nullable=True),
)

article = Table(
    "article",
    metadata,
    Column("id", PK_INT, primary_key=True, autoincrement=True),
    Column("tenant_id", PK_INT, ForeignKey("workspace.id"), nullable=False),
    Column("title", String(120), nullable=False),
    Column("keyword", String(60), nullable=False),
    Column("content", Text, nullable=False),
    Column("published", Integer, nullable=False, server_default="0"),
    Column("source", String(120), nullable=False, server_default="人工录入"),
    Column("updated_at", TZDateTime(), nullable=True),
)
Index("ix_article_tenant_published", article.c.tenant_id, article.c.published)

citation = Table(
    "citation",
    metadata,
    Column("task_id", PK_INT, ForeignKey("task.id"), primary_key=True),
    Column("article_id", PK_INT, ForeignKey("article.id"), nullable=True),
)

delivery = Table(
    "delivery",
    metadata,
    Column("task_id", PK_INT, ForeignKey("task.id"), primary_key=True),
    Column("sender", String(255), nullable=False),
    Column("status", String(20), nullable=False),
    Column("revision", Integer, nullable=True),
    Column("epoch", Integer, nullable=True),
    Column("gap", Integer, nullable=True),
    Column("updated", TZDateTime(), nullable=False),
    Column("reference", String(255), nullable=False, unique=True),
    Column("resolution", Text, nullable=True),
    Column("approval_id", Integer, nullable=True),
    Column("approval_version", Integer, nullable=True),
    Column("recipient", String(255), nullable=False, server_default=""),
    Column("channel", String(16), nullable=False, server_default="email"),
    Column("content_digest", String(64), nullable=False, server_default=""),
    Column("sender_config_version", Integer, nullable=True),
)
Index("delivery_status", delivery.c.status)
Index("ix_delivery_status_updated", delivery.c.status, delivery.c.updated)
Index("ix_delivery_task_status_upd", delivery.c.task_id, delivery.c.status, delivery.c.updated)

pipeline = Table(
    "pipeline",
    metadata,
    Column("tenant_id", PK_INT, ForeignKey("workspace.id"), primary_key=True),
    Column("nodes", String(120), nullable=False),
    Column("extra", Text, nullable=False),
)

specialist = Table(
    "specialist",
    metadata,
    Column("id", PK_INT, primary_key=True, autoincrement=True),
    Column("tenant_id", PK_INT, ForeignKey("workspace.id"), nullable=False),
    Column("name", String(80), nullable=False),
    Column("keyword", String(60), nullable=False),
    Column("tone", String(20), nullable=False),
    Column("enabled", Integer, nullable=False, server_default="1"),
    UniqueConstraint("tenant_id", "name", name="uq_specialist_tenant_name"),
)
Index(
    "specialist_keyword",
    specialist.c.tenant_id,
    func.lower(specialist.c.keyword),
    unique=True,
)

assignment = Table(
    "assignment",
    metadata,
    Column("task_id", PK_INT, ForeignKey("task.id"), primary_key=True),
    Column("agent_name", String(80), nullable=False),
    Column("specialist_id", PK_INT, ForeignKey("specialist.id"), nullable=True),
)

subscription = Table(
    "subscription",
    metadata,
    Column("tenant_id", PK_INT, ForeignKey("workspace.id"), primary_key=True),
    Column("plan", String(40), nullable=False),
    Column("seats", Integer, nullable=False),
    Column("paused", Integer, nullable=False, server_default="0"),
    CheckConstraint("seats > 0", name="ck_subscription_seats"),
)

operation = Table(
    "operation",
    metadata,
    Column("id", PK_INT, primary_key=True, autoincrement=True),
    Column("tenant_id", PK_INT, ForeignKey("workspace.id"), nullable=True),
    Column("operator_id", PK_INT, ForeignKey("member.id"), nullable=True),
    Column("changed_at", TZDateTime(), nullable=False),
    Column("previous", Text, nullable=False),
    Column("current", Text, nullable=False),
    Column("reason", Text, nullable=False),
)

portrait = Table(
    "portrait",
    metadata,
    Column("tenant_id", PK_INT, nullable=False),
    Column("customer_id", PK_INT, primary_key=True),
    Column("industry", String(80), nullable=False),
    Column("scale", String(80), nullable=False),
    Column("needs", Text, nullable=False),
    Column("obstacle", Text, nullable=False),
    ForeignKeyConstraint(
        ["tenant_id", "customer_id"],
        ["customer.tenant_id", "customer.id"],
        name="fk_portrait_customer",
    ),
)

deal = Table(
    "deal",
    metadata,
    Column("id", PK_INT, primary_key=True, autoincrement=True),
    Column("tenant_id", PK_INT, nullable=False),
    Column("customer_id", PK_INT, nullable=False),
    Column("title", String(120), nullable=False),
    Column("cents", PK_INT, nullable=False),
    Column("expected", String(10), nullable=False),
    Column("stage", Integer, nullable=False, server_default="0"),
    Column("version", Integer, nullable=False, server_default="1"),
    Column("created", TZDateTime(), nullable=False),
    ForeignKeyConstraint(
        ["tenant_id", "customer_id"],
        ["customer.tenant_id", "customer.id"],
        name="fk_deal_customer",
    ),
    CheckConstraint("cents >= 0", name="ck_deal_cents"),
    CheckConstraint("stage BETWEEN 0 AND 5", name="ck_deal_stage"),
)
Index(
    "one_open_deal",
    deal.c.customer_id,
    unique=True,
    sqlite_where=text("stage < 4"),
    postgresql_where=text("stage < 4"),
)
Index("deal_scope", deal.c.tenant_id, deal.c.customer_id, deal.c.id)

milestone = Table(
    "milestone",
    metadata,
    Column("id", PK_INT, primary_key=True, autoincrement=True),
    Column("deal_id", PK_INT, ForeignKey("deal.id"), nullable=False),
    Column("stage", Integer, nullable=False),
    Column("cents", PK_INT, nullable=False),
    Column("expected", String(10), nullable=False),
    Column("actor", String(255), nullable=False),
    Column("stamp", TZDateTime(), nullable=False),
    Column("note", Text, nullable=False),
)
Index("deal_history", milestone.c.deal_id, milestone.c.id)

bill = Table(
    "bill",
    metadata,
    Column("id", PK_INT, primary_key=True, autoincrement=True),
    Column("tenant_id", PK_INT, ForeignKey("workspace.id"), nullable=False),
    Column("period", String(7), nullable=False),
    Column("plan", String(40), nullable=False),
    Column("seats", Integer, nullable=False),
    Column("price", PK_INT, nullable=False),
    Column("state", String(16), nullable=False),
    Column("issued", TZDateTime(), nullable=False),
    Column("issuer", PK_INT, ForeignKey("member.id"), nullable=False),
    Column("updated", TZDateTime(), nullable=True),
    Column("operator_id", PK_INT, ForeignKey("member.id"), nullable=True),
    Column("memo", Text, nullable=True),
    CheckConstraint("price >= 0", name="ck_bill_price"),
    CheckConstraint("state IN ('open','paid','void')", name="ck_bill_state"),
)
Index(
    "one_bill",
    bill.c.tenant_id,
    bill.c.period,
    unique=True,
    sqlite_where=text("state != 'void'"),
    postgresql_where=text("state != 'void'"),
)

branch_rule = Table(
    "branch_rule",
    metadata,
    Column("tenant_id", PK_INT, ForeignKey("workspace.id"), primary_key=True),
    Column("definition", Text, nullable=False),
)

execution = Table(
    "execution",
    metadata,
    Column("id", PK_INT, primary_key=True, autoincrement=True),
    Column("tenant_id", PK_INT, nullable=False),
    Column("task_id", PK_INT, nullable=False),
    Column("version", Integer, nullable=False),
    Column("revision", Integer, nullable=False),
    Column("created", TZDateTime(), nullable=False),
    Column("steps", Text, nullable=False),
    ForeignKeyConstraint(
        ["tenant_id", "task_id"],
        ["task.tenant_id", "task.id"],
        name="fk_execution_task",
    ),
    UniqueConstraint("task_id", "version", name="uq_execution_task_version"),
)
Index("ix_execution_tenant_task_id", execution.c.tenant_id, execution.c.task_id, execution.c.id)

client_memory = Table(
    "client_memory",
    metadata,
    Column("id", PK_INT, primary_key=True, autoincrement=True),
    Column("tenant_id", PK_INT, nullable=False),
    Column("customer_id", PK_INT, nullable=False),
    Column("kind", String(40), nullable=False),
    Column("content", Text, nullable=False),
    Column("created", TZDateTime(), nullable=False),
    ForeignKeyConstraint(
        ["tenant_id", "customer_id"],
        ["customer.tenant_id", "customer.id"],
        name="fk_client_memory_customer",
    ),
)
Index("recall_client", client_memory.c.tenant_id, client_memory.c.customer_id, client_memory.c.id)

agent_run = Table(
    "agent_run",
    metadata,
    Column("id", PK_INT, primary_key=True, autoincrement=True),
    Column("tenant_id", PK_INT, nullable=False),
    Column("task_id", PK_INT, nullable=False),
    Column("version", Integer, nullable=False),
    Column("created", TZDateTime(), nullable=False),
    Column("source", String(200), nullable=False),
    Column("intent", String(80), nullable=False),
    Column("trace", Text, nullable=False),
    ForeignKeyConstraint(
        ["tenant_id", "task_id"],
        ["task.tenant_id", "task.id"],
        name="fk_agent_run_task",
    ),
)
Index("agent_history", agent_run.c.tenant_id, agent_run.c.task_id, agent_run.c.id)

model_connection = Table(
    "model_connection",
    metadata,
    Column("tenant_id", PK_INT, ForeignKey("workspace.id"), primary_key=True),
    Column("base_url", String(512), nullable=False),
    Column("model_ids", Text, nullable=False),
    Column("encrypted_key", Text, nullable=False),
)

# --- Email compliance tables (P0 #8) ---------------------------------------

unsubscribe = Table(
    "unsubscribe",
    metadata,
    Column("id", PK_INT, primary_key=True, autoincrement=True),
    Column("tenant_id", PK_INT, ForeignKey("workspace.id"), nullable=False),
    Column("email", String(255), nullable=False),
    Column("reason", String(200), nullable=False, server_default=""),
    Column("source", String(40), nullable=False, server_default="recipient"),
    Column("created_at", TZDateTime(), nullable=False),
    UniqueConstraint("tenant_id", "email", name="uq_unsubscribe_tenant_email"),
)
Index("ix_unsubscribe_tenant_email", unsubscribe.c.tenant_id, unsubscribe.c.email)

bounce_event = Table(
    "bounce_event",
    metadata,
    Column("id", PK_INT, primary_key=True, autoincrement=True),
    Column("tenant_id", PK_INT, ForeignKey("workspace.id"), nullable=False),
    Column("task_id", PK_INT, ForeignKey("task.id"), nullable=True),
    Column("email", String(255), nullable=False),
    Column("event_type", String(32), nullable=False),
    Column("detail", Text, nullable=False, server_default=""),
    Column("created_at", TZDateTime(), nullable=False),
    CheckConstraint("event_type IN ('hard_bounce','soft_bounce','complaint')", name="ck_bounce_type"),
)
Index("ix_bounce_tenant_email", bounce_event.c.tenant_id, bounce_event.c.email)

# --- Enterprise audit & LLM governance tables (Phase 4) ----------------------

audit_log = Table(
    "audit_log",
    metadata,
    Column("id", PK_INT, primary_key=True, autoincrement=True),
    Column("tenant_id", PK_INT, nullable=False),
    Column("actor", String(255), nullable=False),
    Column("role", String(32), nullable=False),
    Column("action", String(64), nullable=False),
    Column("resource", String(120), nullable=False, server_default=""),
    Column("detail", Text, nullable=False, server_default=""),
    Column("ip", String(64), nullable=False, server_default=""),
    Column("request_id", String(64), nullable=False, server_default=""),
    Column("created_at", TZDateTime(), nullable=False),
)
Index("ix_audit_log_tenant_id", audit_log.c.tenant_id, audit_log.c.id)
Index("ix_audit_log_action", audit_log.c.tenant_id, audit_log.c.action)

llm_usage = Table(
    "llm_usage",
    metadata,
    Column("id", PK_INT, primary_key=True, autoincrement=True),
    Column("tenant_id", PK_INT, nullable=False),
    Column("call_id", String(96), nullable=True),
    Column("model", String(160), nullable=False),
    Column("purpose", String(40), nullable=False, server_default="chat"),
    Column("prompt_tokens", Integer, nullable=False, server_default="0"),
    Column("completion_tokens", Integer, nullable=False, server_default="0"),
    Column("total_tokens", Integer, nullable=False, server_default="0"),
    Column("latency_ms", Integer, nullable=False, server_default="0"),
    Column("status", String(24), nullable=False, server_default="ok"),
    Column("created_at", TZDateTime(), nullable=False),
)
Index("ix_llm_usage_tenant_created", llm_usage.c.tenant_id, llm_usage.c.created_at)
Index(
    "uq_llm_usage_tenant_call_id",
    llm_usage.c.tenant_id,
    llm_usage.c.call_id,
    unique=True,
    sqlite_where=text("call_id IS NOT NULL"),
    postgresql_where=text("call_id IS NOT NULL"),
)

# --- Enterprise integrations: API tokens & outbound webhooks (Phase 5) -------

api_token = Table(
    "api_token",
    metadata,
    Column("id", PK_INT, primary_key=True, autoincrement=True),
    Column("tenant_id", PK_INT, ForeignKey("workspace.id"), nullable=False),
    Column("member_id", PK_INT, ForeignKey("member.id"), nullable=False),
    Column("name", String(80), nullable=False),
    Column("prefix", String(16), nullable=False),
    Column("token_hash", String(64), nullable=False, unique=True),
    Column("scopes", String(200), nullable=False, server_default="read,write"),
    Column("last_used_at", TZDateTime(), nullable=True),
    Column("revoked_at", TZDateTime(), nullable=True),
    Column("created_at", TZDateTime(), nullable=False),
)
Index("ix_api_token_tenant", api_token.c.tenant_id, api_token.c.id)

webhook_endpoint = Table(
    "webhook_endpoint",
    metadata,
    Column("id", PK_INT, primary_key=True, autoincrement=True),
    Column("tenant_id", PK_INT, ForeignKey("workspace.id"), nullable=False),
    Column("url", String(512), nullable=False),
    Column("events", String(255), nullable=False),
    Column("secret_hash", String(64), nullable=False),
    Column("signing_secret", Text, nullable=False),
    Column("enabled", Integer, nullable=False, server_default="1"),
    Column("last_status", Integer, nullable=True),
    Column("last_error", String(255), nullable=False, server_default=""),
    Column("created_at", TZDateTime(), nullable=False),
)
Index("ix_webhook_tenant", webhook_endpoint.c.tenant_id, webhook_endpoint.c.id)

webhook_delivery = Table(
    "webhook_delivery",
    metadata,
    Column("id", PK_INT, primary_key=True, autoincrement=True),
    Column("tenant_id", PK_INT, ForeignKey("workspace.id"), nullable=False),
    Column("endpoint_id", PK_INT, ForeignKey("webhook_endpoint.id", ondelete="CASCADE"), nullable=False),
    Column("event", String(40), nullable=False),
    Column("event_id", String(64), nullable=False, server_default=""),
    Column("payload", Text, nullable=False),
    Column("status", String(16), nullable=False, server_default="pending"),
    Column("attempts", Integer, nullable=False, server_default="0"),
    Column("max_attempts", Integer, nullable=False, server_default="5"),
    Column("last_attempt_id", String(64), nullable=False, server_default=""),
    Column("next_attempt_at", TZDateTime(), nullable=False),
    Column("last_status", Integer, nullable=True),
    Column("last_error", String(255), nullable=False, server_default=""),
    Column("created_at", TZDateTime(), nullable=False),
    Column("updated_at", TZDateTime(), nullable=False),
)
Index("ix_webhook_delivery_due", webhook_delivery.c.status, webhook_delivery.c.next_attempt_at)
Index("ix_webhook_delivery_tenant", webhook_delivery.c.tenant_id, webhook_delivery.c.id)
Index("ix_webhook_delivery_event_id", webhook_delivery.c.tenant_id, webhook_delivery.c.event_id)

webhook_attempt = Table(
    "webhook_attempt",
    metadata,
    Column("id", PK_INT, primary_key=True, autoincrement=True),
    Column("tenant_id", PK_INT, ForeignKey("workspace.id"), nullable=False),
    Column("delivery_id", PK_INT, ForeignKey("webhook_delivery.id", ondelete="CASCADE"), nullable=False),
    Column("attempt_id", String(64), nullable=False, unique=True),
    Column("status_code", Integer, nullable=True),
    Column("error", String(255), nullable=False, server_default=""),
    Column("attempted_at", TZDateTime(), nullable=False),
)
Index(
    "ix_webhook_attempt_delivery",
    webhook_attempt.c.tenant_id,
    webhook_attempt.c.delivery_id,
    webhook_attempt.c.id,
)

# --- Iteration 2: Agent feedback & draft snapshots ---------------------------

agent_feedback = Table(
    "agent_feedback",
    metadata,
    Column("id", PK_INT, primary_key=True, autoincrement=True),
    Column("tenant_id", PK_INT, ForeignKey("workspace.id"), nullable=False),
    Column("task_id", PK_INT, nullable=False),
    Column("customer_id", PK_INT, nullable=True),
    Column("actor", String(255), nullable=False),
    Column("actor_id", PK_INT, nullable=True),
    Column("recorded_on", String(10), nullable=True),
    Column("review_on", String(10), nullable=True),
    Column("verdict", String(20), nullable=False),
    Column("feedback_type", String(32), nullable=False, server_default=""),
    Column("reason", Text, nullable=False, server_default=""),
    Column("created_at", TZDateTime(), nullable=False),
    ForeignKeyConstraint(
        ["tenant_id", "task_id"],
        ["task.tenant_id", "task.id"],
        name="fk_agent_feedback_task",
    ),
    ForeignKeyConstraint(
        ["tenant_id", "customer_id"],
        ["customer.tenant_id", "customer.id"],
        name="fk_agent_feedback_customer",
    ),
    CheckConstraint(
        "verdict IN ('accepted','edited','rejected','manual')", name="ck_agent_feedback_verdict"
    ),
    CheckConstraint(
        "feedback_type IN ('','interested','needs_time','not_interested','unsubscribed','other')",
        name="ck_agent_feedback_type",
    ),
)
Index("ix_feedback_customer", agent_feedback.c.tenant_id, agent_feedback.c.customer_id, agent_feedback.c.id)
Index(
    "ix_feedback_tenant_review",
    agent_feedback.c.tenant_id,
    agent_feedback.c.review_on,
    agent_feedback.c.customer_id,
)
Index("ix_agent_feedback_task", agent_feedback.c.tenant_id, agent_feedback.c.task_id, agent_feedback.c.id)

draft_snapshot = Table(
    "draft_snapshot",
    metadata,
    Column("id", PK_INT, primary_key=True, autoincrement=True),
    Column("tenant_id", PK_INT, ForeignKey("workspace.id"), nullable=False),
    Column("task_id", PK_INT, nullable=False),
    Column("version", Integer, nullable=False),
    Column("kind", String(20), nullable=False, server_default="generated"),
    Column("subject", Text, nullable=False),
    Column("body", Text, nullable=False),
    Column("source", String(200), nullable=False, server_default=""),
    Column("author", String(255), nullable=False, server_default=""),
    Column("created_at", TZDateTime(), nullable=False),
    ForeignKeyConstraint(
        ["tenant_id", "task_id"],
        ["task.tenant_id", "task.id"],
        name="fk_draft_snapshot_task",
    ),
    CheckConstraint("kind IN ('generated','saved','approved')", name="ck_draft_snapshot_kind"),
)
Index("ix_draft_snapshot_task", draft_snapshot.c.tenant_id, draft_snapshot.c.task_id, draft_snapshot.c.id)

# --- Iteration 3: Outbound email controls & runtime monitoring ---------------

outbound_policy = Table(
    "outbound_policy",
    metadata,
    Column("tenant_id", PK_INT, ForeignKey("workspace.id"), primary_key=True),
    Column("daily_limit", Integer, nullable=False, server_default="20"),
    Column("whitelist", Text, nullable=False, server_default=""),
    Column("whitelist_enforced", Integer, nullable=False, server_default="0"),
    Column("emergency_paused", Integer, nullable=False, server_default="0"),
    Column("pause_reason", String(200), nullable=False, server_default=""),
    Column("updated_at", TZDateTime(), nullable=True),
    Column("updated_by", String(255), nullable=False, server_default=""),
    CheckConstraint("daily_limit BETWEEN 0 AND 20", name="ck_outbound_daily_limit"),
)

outbound_quota = Table(
    "outbound_quota",
    metadata,
    Column("tenant_id", PK_INT, ForeignKey("workspace.id"), primary_key=True),
    Column("day", String(10), primary_key=True),
    Column("reserved_count", Integer, nullable=False, server_default="0"),
    Column("updated_at", TZDateTime(), nullable=False),
    CheckConstraint("reserved_count >= 0", name="ck_outbound_quota_nonneg"),
)

system_flag = Table(
    "system_flag",
    metadata,
    Column("key", String(64), primary_key=True),
    Column("value", Text, nullable=False, server_default=""),
    Column("reason", String(200), nullable=False, server_default=""),
    Column("updated_at", TZDateTime(), nullable=False),
    Column("updated_by", String(255), nullable=False, server_default=""),
)

worker_heartbeat = Table(
    "worker_heartbeat",
    metadata,
    Column("worker_id", String(80), primary_key=True),
    Column("last_seen_at", TZDateTime(), nullable=False),
    Column("last_tick_ms", Integer, nullable=False, server_default="0"),
    Column("processed_emails", Integer, nullable=False, server_default="0"),
    Column("processed_webhooks", Integer, nullable=False, server_default="0"),
    Column("status", String(32), nullable=False, server_default="ok"),
    Column("detail", String(200), nullable=False, server_default=""),
)
