import os

from sqlalchemy import create_engine, MetaData
from sqlalchemy.ext.declarative import declarative_base, DeclarativeMeta
from sqlalchemy.orm import sessionmaker

from configs import SQLALCHEMY_DATABASE_URI, ECHO_SQL
from server.utils import aes_decrypt_placeholder, get_tool_config

try:
    from configs import DATABASE_SCHEMA
except ImportError:
    DATABASE_SCHEMA = None
import json
import re
from sqlalchemy.dialects.postgresql import base as pg_base
from sqlalchemy.dialects.mysql import base as mysql_base

_original_pg_parse_server_version = pg_base.PGDialect._get_server_version_info


def _patched_pg_get_server_version_info(self, connection):
    v = connection.exec_driver_sql("select pg_catalog.version()").scalar()

    # 1.1 匹配原生 PostgreSQL / EnterpriseDB
    m = re.match(
        r".*(?:PostgreSQL|EnterpriseDB) "
        r"(\d+)\.?(\d+)?(?:\.(\d+))?(?:\.\d+)?(?:devel|beta)?",
        v
    )

    # 1.2 匹配 TeleDB
    if not m:
        m = re.match(r".*TeleDB V?(\d+)\.?(\d+)?(?:\.(\d+))?", v)

    if not m:
        raise AssertionError("Could not determine version from string '%s'" % v)

    return tuple([int(x) for x in m.group(1, 2, 3) if x is not None])


pg_base.PGDialect._get_server_version_info = _patched_pg_get_server_version_info

_original_mysql_parse_server_version = mysql_base.MySQLDialect._parse_server_version


def _patched_mysql_parse_server_version(self, val):
    # 如果检测到是 TeleDB，直接提取纯数字版本号并绕过原生复杂解析
    teledb_match = re.match(r".*TeleDB V?(\d+)\.?(\d+)?(?:\.(\d+))?", val)
    if teledb_match:
        # 提取出类似 (5, 1, 9) 的元组
        version_info = tuple(int(x) for x in teledb_match.group(1, 2, 3) if x is not None)

        # 欺骗 SQLAlchemy，让它认为这不是 MariaDB，而是标准的 MySQL
        self._mariadb_normalized_version_info = version_info
        self._set_mariadb(False, version_info)

        # 确保版本号不低于 SQLAlchemy 支持的最低要求 (5.0.2)
        if version_info < (5, 0, 2):
            raise NotImplementedError("TeleDB version info is too low.")

        self.server_version_info = version_info
        return version_info

    # 如果不是 TeleDB，则调用原有的 MySQL 解析逻辑
    return _original_mysql_parse_server_version(self, val)


mysql_base.MySQLDialect._parse_server_version = _patched_mysql_parse_server_version


def create_engine_wrapper(
        uri=SQLALCHEMY_DATABASE_URI,
        json_serializer=lambda obj: json.dumps(obj, ensure_ascii=False),
        pool_size=int(os.environ.get("DB_POOL_SIZE", 30)),
        pool_recycle=int(os.environ.get("DB_POOL_RECYCLE", 1800)),
        pool_pre_ping=True, pool_timeout=int(os.environ.get("DB_POOL_TIMEOUT", 30)),
        echo=ECHO_SQL, connect_args=None
):
    if connect_args is None:
        connect_args = {}
    key = get_tool_config().TOOL_CONFIG.get("aes", {}).get("key")
    return create_engine(
        url=aes_decrypt_placeholder(uri, key), json_serializer=json_serializer, pool_size=pool_size,
        pool_recycle=pool_recycle,
        pool_pre_ping=pool_pre_ping, pool_timeout=pool_timeout, echo=echo,
        connect_args=connect_args
    )


engine = create_engine_wrapper()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

metadata = MetaData(
    schema=DATABASE_SCHEMA
)

Base: DeclarativeMeta = declarative_base(metadata=metadata)
