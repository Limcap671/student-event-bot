from datetime import datetime, timezone

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, String, UniqueConstraint, create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker


def now() -> datetime:
    return datetime.now(timezone.utc)


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


class Base(DeclarativeBase):
    pass


class Event(Base):
    __tablename__ = "events"
    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(String(250))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    organizer: Mapped[str] = mapped_column(String(32))
    days_before: Mapped[int] = mapped_column(default=3)
    reminder_hours: Mapped[int] = mapped_column(default=24)
    max_reminders: Mapped[int] = mapped_column(default=2)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    capacity: Mapped[int | None] = mapped_column(Integer)
    registration_open: Mapped[bool] = mapped_column(Boolean, default=True)


class Account(Base):
    __tablename__ = "accounts"
    telegram_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    username: Mapped[str | None] = mapped_column(String(32), unique=True)


class Registration(Base):
    __tablename__ = "registrations"
    __table_args__ = (UniqueConstraint("event_id", "source_id"),
                      UniqueConstraint("event_id", "telegram_id"))
    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"), index=True)
    source_id: Mapped[str] = mapped_column(String(100))
    name: Mapped[str] = mapped_column(String(250))
    group: Mapped[str] = mapped_column(String(100), default="")
    vk_url: Mapped[str | None] = mapped_column(String(2048))
    username: Mapped[str] = mapped_column(String(32), index=True)
    telegram_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    response: Mapped[str | None] = mapped_column(String(40))
    responded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sends: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivery_error: Mapped[str | None] = mapped_column(String(100))
    blocked: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(24), default="main")
    generation: Mapped[int] = mapped_column(Integer, default=1)
    queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    offer_token: Mapped[int] = mapped_column(Integer, default=0)
    offer_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reserved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notified: Mapped[bool] = mapped_column(Boolean, default=False)
    manual_notified: Mapped[bool] = mapped_column(Boolean, default=False)


class FinalNotice(Base):
    __tablename__ = "final_notices"
    registration_id: Mapped[int] = mapped_column(ForeignKey("registrations.id"), primary_key=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class FeedbackCampaign(Base):
    __tablename__ = "feedback_campaigns"
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"), primary_key=True)
    admin_id: Mapped[int] = mapped_column(BigInteger)
    preview_code: Mapped[str | None] = mapped_column(String(32))
    preview_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    audience_hash: Mapped[str] = mapped_column(String(64))
    message_html: Mapped[str] = mapped_column(String(4096))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    flood_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class FeedbackDelivery(Base):
    __tablename__ = "feedback_deliveries"
    event_id: Mapped[int] = mapped_column(ForeignKey("feedback_campaigns.event_id"), primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    state: Mapped[str] = mapped_column(String(16))
    retry_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class RoomPlan(Base):
    __tablename__ = "room_plans"
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"), primary_key=True)
    choices: Mapped[str] = mapped_column(String(160))
    preview: Mapped[str | None] = mapped_column(String(32))


class RoomAssignment(Base):
    __tablename__ = "room_assignments"
    registration_id: Mapped[int] = mapped_column(ForeignKey("registrations.id"), primary_key=True)
    generation: Mapped[int] = mapped_column(primary_key=True)
    draft: Mapped[str | None] = mapped_column(String(32))
    published: Mapped[str | None] = mapped_column(String(32))
    version: Mapped[int] = mapped_column(default=0)
    sent_version: Mapped[int] = mapped_column(default=0)
    last_room: Mapped[str | None] = mapped_column(String(32))
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OrganizerAlert(Base):
    __tablename__ = "organizer_alerts"
    registration_id: Mapped[int] = mapped_column(ForeignKey("registrations.id"), primary_key=True)
    generation: Mapped[int] = mapped_column(primary_key=True)
    admin_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    delivered: Mapped[bool] = mapped_column(default=False)
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class History(Base):
    __tablename__ = "registration_history"
    id: Mapped[int] = mapped_column(primary_key=True)
    registration_id: Mapped[int] = mapped_column(ForeignKey("registrations.id"), index=True)
    generation: Mapped[int] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Revision(Base):
    __tablename__ = "revision"
    id: Mapped[int] = mapped_column(primary_key=True)
    value: Mapped[int] = mapped_column(default=0)
    synced: Mapped[int] = mapped_column(default=-1)


def dirty(session) -> None:
    # Atomic increment prevents losing a change while a Sheets request is in flight.
    session.query(Revision).filter_by(id=1).update({Revision.value: Revision.value + 1})


def database(url: str):
    engine = create_engine(url, pool_pre_ping=True)
    with engine.begin() as connection:
        # Serialize the additive upgrade if deployments briefly overlap.
        if connection.dialect.name == "postgresql":
            connection.execute(text("SELECT pg_advisory_xact_lock(817260711)"))
        Base.metadata.create_all(connection)
        additions = {
            "events": {"capacity": "INTEGER", "registration_open": "BOOLEAN NOT NULL DEFAULT TRUE"},
            "registrations": {"status": "VARCHAR(24) NOT NULL DEFAULT 'main'",
                "generation": "INTEGER NOT NULL DEFAULT 1", "queued_at": "TIMESTAMP",
                "offer_token": "INTEGER NOT NULL DEFAULT 0", "offer_deadline": "TIMESTAMP",
                "reserved_at": "TIMESTAMP", "notified": "BOOLEAN NOT NULL DEFAULT FALSE",
                "manual_notified": "BOOLEAN NOT NULL DEFAULT FALSE"}}
        schema_upgraded = False
        for table, columns in additions.items():
            existing = {c["name"] for c in inspect(connection).get_columns(table)}
            for name, definition in columns.items():
                if name not in existing:
                    connection.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {definition}"))
                    schema_upgraded = True
        if schema_upgraded:
            connection.execute(text("UPDATE revision SET value = value + 1 WHERE id = 1"))
        upgraded = "vk_url" not in {column["name"] for column in inspect(connection).get_columns("registrations")}
        if upgraded:
            connection.execute(text("ALTER TABLE registrations ADD COLUMN vk_url VARCHAR(2048)"))
            # Persist the resync request in the same transaction as the upgrade.
            connection.execute(text("UPDATE revision SET value = value + 1 WHERE id = 1"))
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory.begin() as session:
        if session.get(Revision, 1) is None:
            session.add(Revision(id=1, value=0, synced=-1))
    return factory
