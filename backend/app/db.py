"""业务数据库（PostgreSQL）：个人家电名单 + 维修历史。"""
import json

from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    func,
)
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import BASE_DIR, settings

engine = create_engine(settings.database_url, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False)


class Base(DeclarativeBase):
    """ORM 基类（SQLAlchemy 2.0 风格，Alembic 读取其 metadata）。"""


class Appliance(Base):
    __tablename__ = "appliances"

    id = Column(Integer, primary_key=True)
    # 归属用户（guest JWT 的 sub）；旧数据为 NULL，对任何新用户均不可见
    user_id = Column(String, nullable=True, index=True)
    brand = Column(String, nullable=False)
    model = Column(String, nullable=False)
    category = Column(String, default="冰箱")
    category_en = Column(String, default="refrigerator")
    purchase_date = Column(String, default="")
    warranty = Column(String, default="")
    created_at = Column(DateTime, server_default=func.now())

    def to_dict(self):
        return {
            "id": self.id,
            "brand": self.brand,
            "model": self.model,
            "category": self.category,
            "category_en": self.category_en,
            "date": self.purchase_date,
            "warranty": self.warranty,
        }


class RepairHistory(Base):
    __tablename__ = "repair_history"

    id = Column(Integer, primary_key=True)
    # 归属用户（guest JWT 的 sub）；旧数据为 NULL，对任何新用户均不可见
    user_id = Column(String, nullable=True, index=True)
    brand = Column(String, nullable=False)
    model = Column(String, default="")
    level = Column(String, default="yellow")
    issue = Column(String, default="")
    detail = Column(String, default="")
    # 压缩后的引用来源（JSON 数组文本；旧记录为空，不改变旧接口形状）
    citations = Column(Text, default="")
    # 可选关联个人家电名单；家电删除时置空，保留历史记录（旧数据兼容）
    appliance_id = Column(
        Integer,
        ForeignKey("appliances.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    created_at = Column(DateTime, server_default=func.now())

    def to_dict(self):
        out = {
            "id": self.id,
            "brand": self.brand,
            "model": self.model,
            "level": self.level,
            "issue": self.issue,
            "detail": self.detail,
            "appliance_id": self.appliance_id,
            "date": (self.created_at.strftime("%m-%d") if self.created_at else "刚刚"),
        }
        if self.citations:
            try:
                parsed = json.loads(self.citations)
            except (TypeError, ValueError):
                parsed = []
            if isinstance(parsed, list) and parsed:
                out["citations"] = parsed
        return out


class UserMemory(Base):
    """长期记忆：跨会话保留的用户信息（偏好 / 事实 / 结论）。

    按 (user_id, key) 唯一——同 key 覆盖即为"记忆更新"，避免同一事实存多份。
    """

    __tablename__ = "user_memory"
    __table_args__ = (
        UniqueConstraint("user_id", "key", name="uq_user_memory_user_id_key"),
    )

    id = Column(Integer, primary_key=True)
    user_id = Column(String, index=True, nullable=False)
    key = Column(String, nullable=False)          # 如「品牌」「偏好」「结论」
    value = Column(String, nullable=False)        # 如「海尔冰箱」
    category = Column(String, default="fact")     # preference | fact | conclusion
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    def to_dict(self):
        return {
            "id": self.id,
            "key": self.key,
            "value": self.value,
            "category": self.category,
            "updated": self.updated_at.strftime("%m-%d %H:%M") if self.updated_at else "",
        }


class DiagnosisFeedback(Base):
    """用户对一次诊断结果的显式反馈（已解决 / 未解决），按 user_id 隔离。

    P1-B07：symptom/diagnosis/comment 均为脱敏后的截断快照，不保存图片/base64/密钥；
    `unresolved` 会关联生成一条 pending 的 BadCaseCandidate（不会自动进入评估集）。
    """

    __tablename__ = "diagnosis_feedback"

    id = Column(Integer, primary_key=True)
    user_id = Column(String, index=True, nullable=False)
    run_id = Column(String, nullable=True)
    trace_id = Column(String, nullable=True, index=True)
    thread_id = Column(String, nullable=True)
    rating = Column(String, index=True, nullable=False)  # resolved | unresolved
    reason_code = Column(String, default="")
    comment = Column(Text, default="")
    safety_level = Column(String, default="")
    evidence_status = Column(String, default="")
    # 诊断快照（已做 PII 脱敏与长度截断；用于 bad case 复盘，不存原图/原始输入）
    symptom = Column(Text, default="")
    diagnosis = Column(Text, default="")
    brand = Column(String, default="")
    category = Column(String, default="refrigerator")
    model = Column(String, default="")
    fault_code = Column(String, default="")
    created_at = Column(DateTime, server_default=func.now())

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "user_id": self.user_id,
            "run_id": self.run_id,
            "trace_id": self.trace_id,
            "thread_id": self.thread_id,
            "rating": self.rating,
            "reason_code": self.reason_code or "",
            "comment": self.comment or "",
            "safety_level": self.safety_level or "",
            "evidence_status": self.evidence_status or "",
            "symptom": self.symptom or "",
            "diagnosis": self.diagnosis or "",
            "brand": self.brand or "",
            "category": self.category or "refrigerator",
            "model": self.model or "",
            "fault_code": self.fault_code or "",
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class BadCaseCandidate(Base):
    """bad case 待审池：`unresolved` 反馈生成的候选，必须管理员审核通过后才导出到评估集。"""

    __tablename__ = "bad_case_candidates"

    id = Column(Integer, primary_key=True)
    feedback_id = Column(
        Integer,
        ForeignKey("diagnosis_feedback.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    user_id = Column(String, index=True, nullable=True)
    trace_id = Column(String, nullable=True, index=True)
    run_id = Column(String, nullable=True)
    prompt_version = Column(String, nullable=True)
    model_version = Column(String, nullable=True)
    dataset_version = Column(String, nullable=True)
    # 脱敏后的诊断快照 + 审核时补充/覆盖的评估标签
    symptom = Column(Text, default="")
    diagnosis = Column(Text, default="")
    brand = Column(String, default="")
    category = Column(String, default="refrigerator")
    model = Column(String, default="")
    fault_code = Column(String, default="")
    expected_level = Column(String, nullable=True)
    # JSON 数组字符串（SQLite/PostgreSQL 通用，避免方言差异）
    expected_keywords = Column(Text, nullable=True)
    status = Column(String, default="pending", index=True)  # pending | approved | rejected
    review_note = Column(Text, default="")
    reviewed_at = Column(DateTime, nullable=True)
    exported_case_id = Column(String, nullable=True)
    created_at = Column(DateTime, server_default=func.now())

    def to_dict(self) -> dict:
        import json

        keywords: list[str] = []
        raw_keywords = getattr(self, "expected_keywords", None)
        if raw_keywords:
            try:
                parsed = json.loads(str(raw_keywords))
                if isinstance(parsed, list):
                    keywords = [str(x) for x in parsed]
            except (TypeError, ValueError):
                keywords = []
        return {
            "id": self.id,
            "feedback_id": self.feedback_id,
            "user_id": self.user_id,
            "trace_id": self.trace_id,
            "run_id": self.run_id,
            "prompt_version": self.prompt_version,
            "model_version": self.model_version,
            "dataset_version": self.dataset_version,
            "symptom": self.symptom or "",
            "diagnosis": self.diagnosis or "",
            "brand": self.brand or "",
            "category": self.category or "refrigerator",
            "model": self.model or "",
            "fault_code": self.fault_code or "",
            "expected_level": self.expected_level,
            "expected_keywords": keywords,
            "status": self.status,
            "review_note": self.review_note or "",
            "reviewed_at": self.reviewed_at.isoformat() if self.reviewed_at else None,
            "exported_case_id": self.exported_case_id,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class ManualEscalation(Base):
    """人工售后队列：用户主动申请，或前端在 red / 证据不足时引导提交。"""

    __tablename__ = "manual_escalations"

    id = Column(Integer, primary_key=True)
    user_id = Column(String, index=True, nullable=False)
    run_id = Column(String, nullable=True)
    trace_id = Column(String, nullable=True, index=True)
    thread_id = Column(String, nullable=True)
    reason = Column(Text, default="")
    safety_level = Column(String, default="")
    evidence_status = Column(String, default="")
    status = Column(String, default="pending_manual", index=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "user_id": self.user_id,
            "run_id": self.run_id,
            "trace_id": self.trace_id,
            "thread_id": self.thread_id,
            "reason": self.reason or "",
            "safety_level": self.safety_level or "",
            "evidence_status": self.evidence_status or "",
            "status": self.status,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


def init_db() -> None:
    """把数据库 schema 迁移到最新版本（Alembic 是唯一 schema 来源）。

    应用启动（FastAPI lifespan）在本机与容器内都会调用这里：
    - 新库：按 `alembic/versions` 依次建表；
    - 旧库（此前由 create_all 建过表、无 alembic_version）：初始迁移会检查已有表并补齐新增列/约束/索引，不丢旧数据。
    """
    from alembic.config import Config

    from alembic import command

    cfg = Config(str(BASE_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BASE_DIR / "alembic"))
    # 通过 attributes 传连接串，避免 ConfigParser 把密码里的 % 当插值
    cfg.attributes["sqlalchemy_url"] = settings.database_url
    command.upgrade(cfg, "head")
