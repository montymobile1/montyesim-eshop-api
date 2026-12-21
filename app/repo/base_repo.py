from typing import TypeVar, Generic, Type, List, Optional

from pydantic import BaseModel

from app.config.config import shared_supabase_client, supabase_client
from app.config.db import DatabaseTables
from app.exceptions import DatabaseException

T = TypeVar("T", bound=BaseModel)


def _env_mode() -> bool:
    # Imported lazily, like app.config.config does, to keep the repositories free of import cycles.
    from app.tenancy import is_env_mode
    return is_env_mode()


class _TenantBound:
    """`client` / `table` of a repository built in multi-tenant mode: resolved on every use from the current
    tenant (its shared, session-free Supabase client), so a repository created at import (outside any tenant)
    serves each request with that request's tenant database.

    A non-data descriptor: a value stored on the instance (single-tenant mode, where __init__ sets client and
    table exactly as before, or a test assigning a mock) always wins over it.
    """

    def __init__(self, attribute: str):
        self.attribute = attribute

    def __get__(self, instance, owner=None):
        if instance is None:
            return self
        table_name = instance.__dict__.get("_tenant_table_name")
        if table_name is None:
            # Single-tenant mode and the attribute was never set (as before: no such attribute).
            raise AttributeError(self.attribute)
        client = shared_supabase_client()
        return client if self.attribute == "client" else client.table(table_name)


class BaseRepository(Generic[T]):
    # Static class variable to hold the singleton supabase client

    # Multi-tenant mode only (see _TenantBound); single-tenant mode stores both on the instance in __init__.
    client = _TenantBound("client")
    table = _TenantBound("table")

    def __init__(self, table_name: DatabaseTables, model: Type[T]):

        if _env_mode():
            self.client = supabase_client()
            self.table = self.client.table(table_name)
        else:
            # Multi-tenant mode: no tenant is known here (repositories are often built at import); client and
            # table resolve from the current tenant on each use. Only session-free calls (table, rpc) are made
            # on a repository client, so the tenant's shared client is safe here.
            self._tenant_table_name = table_name
        self.model = model

    def select(self, tables: dict, where: dict = (), filters: dict = (), limit: int = 1000, offset: int = 0,
               order_by: str = None, desc=False,
               as_model: bool = True) -> List[T]:
        try:
            joins = " , ".join([f"{name}({keys})" for name, keys in tables.items()])
            select = f"*, {joins}" if len(joins) > 0 else "*"
            query = self.table.select(select)
            if len(where) > 0:
                for key, value in where.items():
                    query = query.eq(key, value)
            if len(filters) > 0:
                for key, value in filters.items():
                    query = query.filter(key, "eq", value)
            query = query.limit(limit).offset(offset)
            if order_by:
                query = query.order(order_by, desc=desc)
            response = query.execute()
            if not as_model:
                return response.data if response.data else []
            return [self.model(**item) for item in response.data] if response.data else []
        except Exception as e:
            raise DatabaseException(str(e))

    def get_by_id(self, record_id: str) -> Optional[T]:
        try:
            response = self.table.select("*").eq("id", record_id).execute()
            return self.model(**response.data[0]) if response.data else None
        except Exception as e:
            raise DatabaseException(str(e))

    def select_procedure(self, where: dict = (), function_name: str = '') -> List[T]:
        try:
            response = self.client.rpc(function_name, params=where).execute()
            return [self.model(**item) for item in response.data] if response.data else []
        except Exception as e:
            raise DatabaseException(str(e))

    def get_first_by(self, where: dict, filters: dict = None) -> Optional[T]:
        try:
            myquery = self.table.select("*")
            for key, value in where.items():
                myquery = myquery.eq(key, value)
            if filters:
                for key, value in filters.items():
                    myquery = myquery.filter(key, "eq", value)
            response = myquery.execute()
            return self.model(**response.data[0]) if response.data else None
        except Exception as e:
            raise DatabaseException(str(e))

    def list(self, where: dict, limit: int = None, offset: int = 0, order_by: str = None, desc=False) -> List[T]:
        try:
            query = self.table.select("*")
            for key, value in where.items():
                query = query.eq(key, value)
            if limit is None:
                limit = 1000
            query = query.limit(limit).offset(offset)
            if order_by:
                query = query.order(order_by, desc=desc)
            response = query.execute()
            return [self.model(**item) for item in response.data] if response.data else []
        except Exception as e:
            raise DatabaseException(str(e))

    def list_in(self, where: dict, filter: dict = (), limit: int = 1000, offset: int = 0, order_by: str = None,
                desc=False) -> List[T]:
        try:
            query = self.table.select("*")
            for key, value in where.items():
                query = query.eq(key, value)
            for key, value in filter.items():
                if isinstance(value, list):
                    value_str = f"({','.join(value)})"
                    query = query.filter(key, "in", value_str)
            query = query.limit(limit).offset(offset)
            if order_by:
                query = query.order(order_by, desc=desc)
            response = query.execute()
            return [self.model(**item) for item in response.data] if response.data else []
        except Exception as e:
            raise DatabaseException(str(e))

    def create(self, data: dict) -> Optional[T]:
        try:
            response = self.table.insert(data).execute()
            return self.model(**response.data[0]) if response.data else None
        except Exception as e:
            raise DatabaseException(str(e))

    def upsert(self, data: dict, on_conflict: str):
        try:
            response = self.table.upsert(data, on_conflict=on_conflict).execute()
            return response.data if response.data else None
        except Exception as e:
            raise DatabaseException(str(e))

    def update(self, record_id: str, data: dict):
        try:
            response = self.table.update(data).eq("id", record_id).execute()
            return response.data if response.data else None
        except Exception as e:
            raise DatabaseException(str(e))

    def update_by(self, where: dict, data: dict, filters: dict = None):
        try:
            myquery = self.table.update(data)

            for key, value in where.items():
                myquery = myquery.eq(key, value)
            if filters:
                for key, value in filters.items():
                    myquery = myquery.filter(key, "eq", value)
            response = myquery.execute()
            return response.data if response.data else None
        except Exception as e:
            raise DatabaseException(str(e))

    def delete(self, record_id: str):
        try:
            response = self.table.delete().eq("id", record_id).execute()
            return response.data if response.data else None
        except Exception as e:
            raise DatabaseException(str(e))

    def delete_by(self, where: dict):
        try:
            query = self.table.delete()
            for key, value in where.items():
                query = query.eq(key, value)
            response = query.execute()
            return response.data if response.data else None
        except Exception as e:
            raise DatabaseException(str(e))
