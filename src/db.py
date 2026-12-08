from collections.abc import AsyncGenerator
from datetime import UTC, datetime

from sqlalchemy import Column, DateTime, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlmodel import Field, Relationship, SQLModel

from conf import settings


class DbModel(SQLModel):
    id: int | None = Field(default=None, primary_key=True)
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_type=DateTime(timezone=True),
        sa_column_kwargs={'nullable': False, 'server_default': func.now()},
    )
    updated_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_type=DateTime(timezone=True),
        sa_column_kwargs={'nullable': False, 'server_default': func.now(), 'onupdate': func.now()},
    )


class UserToFavouriteThemes(SQLModel, table=True):
    __tablename__ = 'user_to_favourite_themes'

    user_id: int = Field(foreign_key='users.id', primary_key=True)
    theme_id: int = Field(foreign_key='themes.id', primary_key=True)


class User(DbModel, table=True):
    __tablename__ = 'users'

    email: str | None = Field(default=None, max_length=255, unique=True)
    telegram_id: int | None = Field(default=None, unique=True)
    username: str | None = Field(default=None, max_length=255)
    picture: str = ''
    admin: bool = Field(default=False)

    last_login: datetime | None = Field(
        default=None,
        sa_type=DateTime(timezone=True),
    )

    auth: Auth = Relationship(back_populates='user', sa_relationship_kwargs={'uselist': False})

    themes: list[Theme] = Relationship(back_populates='creator')
    games: list[Game] = Relationship(back_populates='starter')

    favourite_themes: list[Theme] = Relationship(back_populates='favourited_by', link_model=UserToFavouriteThemes)


class Auth(DbModel, table=True):
    __tablename__ = 'auths'

    user_id: int = Field(foreign_key='users.id', unique=True)
    user: User = Relationship(back_populates='auth', sa_relationship_kwargs={'uselist': False})

    access_token: str | None
    id_token: str | None


class Event(SQLModel, table=True):
    """Product analytics event; written only when COLLECT_ANALYTICS=1"""

    __tablename__ = 'events'

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(max_length=64, index=True)
    user_id: int | None = Field(default=None, foreign_key='users.id', ondelete='SET NULL', index=True)
    anon_id: str | None = Field(default=None, max_length=64, index=True)
    platform: str | None = Field(default=None, max_length=16)
    app_version: str | None = Field(default=None, max_length=32)
    props: dict = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False, server_default='{}'))
    created_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_type=DateTime(timezone=True),
        sa_column_kwargs={'nullable': False, 'server_default': func.now(), 'index': True},
    )


class CoverImage(DbModel, table=True):
    __tablename__ = 'cover_images'

    filename: str = Field(max_length=255, unique=True)  # relative to media_dir
    width: int
    height: int
    size: int  # bytes
    uploaded_by: int | None = Field(default=None, foreign_key='users.id')


class Theme(DbModel, table=True):
    __tablename__ = 'themes'

    name: str = Field(max_length=255, unique=True)
    summary: str = Field(max_length=255, default='', sa_column_kwargs={'server_default': ''})
    language: str = Field(default='en', max_length=2)  # ISO 639 alpha-2
    description: dict | None = Field(default=None, sa_column=Column(JSONB))
    created_by: int | None = Field(default=None, foreign_key='users.id')
    public: bool = Field(default=False)
    verified: bool = Field(default=False)
    cover_image_id: int | None = Field(default=None, foreign_key='cover_images.id', ondelete='SET NULL')

    creator: User | None = Relationship(back_populates='themes')
    cover_image: CoverImage | None = Relationship(sa_relationship_kwargs={'lazy': 'joined'})
    games: list[Game] = Relationship(back_populates='theme')

    favourited_by: list[User] = Relationship(back_populates='favourite_themes', link_model=UserToFavouriteThemes)

    @property
    def cover_image_url(self) -> str | None:
        if self.cover_image is None:
            return None
        return f'{settings.media_base_url.rstrip("/")}/{self.cover_image.filename}'


class Game(DbModel, table=True):
    __tablename__ = 'games'

    theme_id: int | None = Field(default=None, foreign_key='themes.id')
    started_by: int | None = Field(default=None, foreign_key='users.id')
    started_at: datetime = Field(sa_type=DateTime(timezone=True))
    ended_at: datetime | None = Field(
        default=None,
        sa_type=DateTime(timezone=True),
    )
    info: dict | None = Field(default=None, sa_column=Column(JSONB))
    points: int
    round: int = Field(default=30)
    skip_penalty: bool = Field(default=True)
    last_word_unlimited: bool = Field(default=False)
    last_word_any_team: bool = Field(default=False)
    difficulty: int = Field(ge=1, le=5)
    words_guessed: list = Field(default_factory=list, sa_column=Column(JSONB))
    words_skipped: list = Field(default_factory=list, sa_column=Column(JSONB))

    # Relationships
    theme: Theme | None = Relationship(back_populates='games')
    starter: User | None = Relationship(back_populates='games')


DATABASE_URL = f'postgresql+asyncpg://{settings.db_user}:{settings.db_pass}@{settings.db_host}:{settings.db_port}/{settings.db_name}'
engine = create_async_engine(DATABASE_URL, echo=False, future=True)
async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def get_db() -> AsyncGenerator[AsyncSession]:
    async with async_session() as session:
        yield session
