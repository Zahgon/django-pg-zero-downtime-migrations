import re
import warnings
from contextlib import contextmanager

import django
from django.conf import settings
from django.contrib.postgres.constraints import ExclusionConstraint
from django.db.backends.ddl_references import Statement, Table
from django.db.backends.postgresql.schema import (
    DatabaseSchemaEditor as PostgresDatabaseSchemaEditor
)
from django.db.models import NOT_PROVIDED


class Unsafe:
    ADD_COLUMN_NOT_NULL = (
        "ADD COLUMN NOT NULL is unsafe operation\n"
        "See details for safe alternative "
        "https://github.com/tbicr/django-pg-zero-downtime-migrations#create-column-not-null"
    )
    ALTER_COLUMN_TYPE = (
        "ALTER COLUMN TYPE is unsafe operation\n"
        "See details for safe alternative "
        "https://github.com/tbicr/django-pg-zero-downtime-migrations#dealing-with-alter-table-alter-column-type"
    )
    ADD_CONSTRAINT_EXCLUDE = (
        "ADD CONSTRAINT EXCLUDE is unsafe operation\n"
        "See details for safe alternative "
        "https://github.com/tbicr/django-pg-zero-downtime-migrations#changes-for-working-logic"
    )
    ALTER_TABLE_RENAME = (
        "ALTER TABLE RENAME is unsafe operation\n"
        "See details for save alternative "
        "https://github.com/tbicr/django-pg-zero-downtime-migrations#rename-models"
    )
    ALTER_TABLE_SET_TABLESPACE = (
        "ALTER TABLE SET TABLESPACE is unsafe operation\n"
        "See details for save alternative "
        "https://github.com/tbicr/django-pg-zero-downtime-migrations#changes-for-working-logic"
    )
    ALTER_TABLE_RENAME_COLUMN = (
        "ALTER TABLE RENAME COLUMN is unsafe operation\n"
        "See details for save alternative "
        "https://github.com/tbicr/django-pg-zero-downtime-migrations#rename-columns"
    )


class UnsafeOperationWarning(Warning):
    pass


class UnsafeOperationException(Exception):
    pass


class DummySQL:
    def __mod__(self, other):
        return DUMMY_SQL

    def format(self, *args, **kwargs):
        pass


DUMMY_SQL = DummySQL()


class Condition:
    def __init__(self, sql, exists, idempotent_mode_only=False):
        self.sql = sql
        self.exists = exists
        self.idempotent_mode_only = idempotent_mode_only

    def __str__(self):
        return self.sql

    def __repr__(self):
        return str(self)

    def __mod__(self, other):
        return self.__class__(
            sql=self.sql % other,
            exists=self.exists,
            idempotent_mode_only=self.idempotent_mode_only,
        )

    def format(self, *args, **kwargs):
        pass


class MultiStatementSQL(list):

    def __init__(self, obj, *args):
        if args:
            obj = [obj] + list(args)
        super().__init__(obj)

    def __str__(self):
        return '\n'.join(s.rstrip(';') + ';' for s in self)

    def __repr__(self):
        return str(self)

    def __mod__(self, other):
        if other is DUMMY_SQL:
            return DUMMY_SQL
        if isinstance(other, (list, tuple)) and any(arg is DUMMY_SQL for arg in other):
            return DUMMY_SQL
        if isinstance(other, dict) and any(val is DUMMY_SQL for val in other.values()):
            return DUMMY_SQL
        return MultiStatementSQL(s % other for s in self)

    def format(self, *args, **kwargs):
        pass


class PGLock:

    def __init__(
        self,
        sql,
        *,
        use_timeouts=False,
        disable_statement_timeout=False,
        idempotent_condition=None,
    ):
        self.sql = sql
        if use_timeouts and disable_statement_timeout:
            raise ValueError("Can't apply use_timeouts and disable_statement_timeout simultaneously.")
        self.use_timeouts = use_timeouts
        self.disable_statement_timeout = disable_statement_timeout
        self.idempotent_condition = idempotent_condition

    def __str__(self):
        return self.sql

    def __repr__(self):
        return str(self)

    def __mod__(self, other):
        if other is DUMMY_SQL:
            return DUMMY_SQL
        if isinstance(other, (list, tuple)) and any(arg is DUMMY_SQL for arg in other):
            return DUMMY_SQL
        if isinstance(other, dict) and any(val is DUMMY_SQL for val in other.values()):
            return DUMMY_SQL
        return self.__class__(
            self.sql % other,
            use_timeouts=self.use_timeouts,
            disable_statement_timeout=self.disable_statement_timeout,
            idempotent_condition=self.idempotent_condition % other
            if self.idempotent_condition is not None else None,
        )

    def format(self, *args, **kwargs):
        pass


class PGAccessExclusive(PGLock):

    def __init__(
        self,
        sql,
        *,
        use_timeouts=True,
        disable_statement_timeout=False,
        idempotent_condition=None,
    ):
        super().__init__(
            sql,
            use_timeouts=use_timeouts,
            disable_statement_timeout=disable_statement_timeout,
            idempotent_condition=idempotent_condition,
        )


class PGShareUpdateExclusive(PGLock):

    def __init__(
        self,
        sql,
        *,
        use_timeouts=False,
        disable_statement_timeout=True,
        idempotent_condition=None,
    ):
        super().__init__(
            sql,
            use_timeouts=use_timeouts,
            disable_statement_timeout=disable_statement_timeout,
            idempotent_condition=idempotent_condition,
        )


class DatabaseSchemaEditorMixin:
    ZERO_TIMEOUT = '0ms'

    _sql_get_lock_timeout = "SELECT setting || unit FROM pg_settings WHERE name = 'lock_timeout'"
    _sql_get_statement_timeout = "SELECT setting || unit FROM pg_settings WHERE name = 'statement_timeout'"
    _sql_set_lock_timeout = "SET lock_timeout TO '%(lock_timeout)s'"
    _sql_set_statement_timeout = "SET statement_timeout TO '%(statement_timeout)s'"

    _sql_identity_exists = (
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = TRIM('\"' FROM '%(table)s') "
        "AND column_name = TRIM('\"' FROM '%(column)s')"
        "AND is_identity = 'YES'"
    )
    _sql_sequence_exists = "SELECT 1 FROM pg_class WHERE relname = TRIM('\"' FROM '%(name)s')"
    _sql_index_exists = "SELECT 1 FROM pg_class WHERE relname = TRIM('\"' FROM '%(name)s')"
    _sql_table_exists = "SELECT 1 FROM pg_class WHERE relname = TRIM('\"' FROM '%(table)s')"
    _sql_new_table_exists = "SELECT 1 FROM pg_class WHERE relname = TRIM('\"' FROM '%(new_table)s')"
    _sql_column_exists = (
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = TRIM('\"' FROM '%(table)s') "
        "AND column_name = TRIM('\"' FROM '%(column)s')"
    )
    _sql_new_column_exists = (
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_name = TRIM('\"' FROM '%(table)s') "
        "AND column_name = TRIM('\"' FROM '%(new_column)s')"
    )
    _sql_constraint_exists = (
        "SELECT 1 FROM information_schema.table_constraints "
        "WHERE table_name = TRIM('\"' FROM '%(table)s') "
        "AND constraint_name = TRIM('\"' FROM '%(name)s')"
    )
    _sql_index_valid = (
        "SELECT 1 "
        "FROM pg_index "
        "WHERE indrelid = TRIM('\"' FROM '%(table)s')::regclass::oid "
        "AND indexrelid = TRIM('\"' FROM '%(name)s')::regclass::oid "
        "AND indisvalid"
    )
    _sql_constraint_valid = (
        "SELECT 1 "
        "FROM pg_constraint "
        "WHERE conrelid = TRIM('\"' FROM '%(table)s')::regclass::oid "
        "AND conname = TRIM('\"' FROM '%(name)s') "
        "AND convalidated"
    )

    sql_alter_sequence_type = PGAccessExclusive(PostgresDatabaseSchemaEditor.sql_alter_sequence_type)
    sql_add_identity = PGAccessExclusive(
        PostgresDatabaseSchemaEditor.sql_add_identity,
        idempotent_condition=Condition(_sql_identity_exists, False),
    )
    sql_drop_indentity = PGAccessExclusive(PostgresDatabaseSchemaEditor.sql_drop_indentity)
    sql_delete_sequence = PGAccessExclusive(PostgresDatabaseSchemaEditor.sql_delete_sequence)
    sql_create_table = PGAccessExclusive(
        PostgresDatabaseSchemaEditor.sql_create_table,
        idempotent_condition=Condition(_sql_table_exists, False),
        use_timeouts=False,
    )

    sql_delete_table = PGAccessExclusive(
        PostgresDatabaseSchemaEditor.sql_delete_table,
        idempotent_condition=Condition(_sql_table_exists, True),
        use_timeouts=False,
    )

    sql_rename_table = PGAccessExclusive(
        PostgresDatabaseSchemaEditor.sql_rename_table,
        idempotent_condition=Condition(_sql_new_table_exists, False),
    )
    sql_retablespace_table = PGAccessExclusive(PostgresDatabaseSchemaEditor.sql_retablespace_table)

    sql_create_column_inline_fk = None
    sql_create_column = PGAccessExclusive(
        PostgresDatabaseSchemaEditor.sql_create_column,
        idempotent_condition=Condition(_sql_column_exists, False),
    )
    sql_alter_column = PGAccessExclusive(PostgresDatabaseSchemaEditor.sql_alter_column)
    sql_delete_column = PGAccessExclusive(
        PostgresDatabaseSchemaEditor.sql_delete_column,
        idempotent_condition=Condition(_sql_column_exists, True),
    )
    sql_rename_column = PGAccessExclusive(
        PostgresDatabaseSchemaEditor.sql_rename_column,
        idempotent_condition=Condition(_sql_new_column_exists, False),
    )

    sql_create_check = MultiStatementSQL(
        PGAccessExclusive(
            "ALTER TABLE %(table)s ADD CONSTRAINT %(name)s CHECK (%(check)s) NOT VALID",
            idempotent_condition=Condition(_sql_constraint_exists, False),
        ),
        PGShareUpdateExclusive(
            "ALTER TABLE %(table)s VALIDATE CONSTRAINT %(name)s",
            disable_statement_timeout=True,
        ),
    )
    sql_delete_check = PGAccessExclusive(
        PostgresDatabaseSchemaEditor.sql_delete_check,
        idempotent_condition=Condition(_sql_constraint_exists, True),
    )

    if django.VERSION[:2] >= (5, 0):
        sql_create_unique = MultiStatementSQL(
            PGShareUpdateExclusive(
                "CREATE UNIQUE INDEX CONCURRENTLY %(name)s ON %(table)s (%(columns)s)%(nulls_distinct)s",
                idempotent_condition=Condition(_sql_index_exists, False),
                disable_statement_timeout=True,
            ),
            PGShareUpdateExclusive(
                "REINDEX INDEX CONCURRENTLY %(name)s",
                idempotent_condition=Condition(_sql_index_valid, False, idempotent_mode_only=True),
                disable_statement_timeout=True,
            ),
            PGAccessExclusive(
                "ALTER TABLE %(table)s ADD CONSTRAINT %(name)s UNIQUE USING INDEX %(name)s%(deferrable)s",
                idempotent_condition=Condition(_sql_constraint_exists, False),
            ),
        )
    else:
        sql_create_unique = MultiStatementSQL(
            PGShareUpdateExclusive(
                "CREATE UNIQUE INDEX CONCURRENTLY %(name)s ON %(table)s (%(columns)s)",
                idempotent_condition=Condition(_sql_index_exists, False),
                disable_statement_timeout=True,
            ),
            PGShareUpdateExclusive(
                "REINDEX INDEX CONCURRENTLY %(name)s",
                idempotent_condition=Condition(_sql_index_valid, False, idempotent_mode_only=True),
                disable_statement_timeout=True,
            ),
            PGAccessExclusive(
                "ALTER TABLE %(table)s ADD CONSTRAINT %(name)s UNIQUE USING INDEX %(name)s%(deferrable)s",
                idempotent_condition=Condition(_sql_constraint_exists, False),
            ),
        )
    sql_delete_unique = PGAccessExclusive(
        PostgresDatabaseSchemaEditor.sql_delete_unique,
        idempotent_condition=Condition(_sql_constraint_exists, True),
    )

    sql_create_fk = MultiStatementSQL(
        PGAccessExclusive(
            "ALTER TABLE %(table)s ADD CONSTRAINT %(name)s FOREIGN KEY (%(column)s) "
            "REFERENCES %(to_table)s (%(to_column)s)%(deferrable)s NOT VALID",
            idempotent_condition=Condition(_sql_constraint_exists, False),
        ),
        PGShareUpdateExclusive(
            "ALTER TABLE %(table)s VALIDATE CONSTRAINT %(name)s",
            disable_statement_timeout=True,
        ),
    )
    sql_delete_fk = PGAccessExclusive(
        PostgresDatabaseSchemaEditor.sql_delete_fk,
        idempotent_condition=Condition(_sql_constraint_exists, True),
    )

    sql_create_pk = MultiStatementSQL(
        PGShareUpdateExclusive(
            "CREATE UNIQUE INDEX CONCURRENTLY %(name)s ON %(table)s (%(columns)s)",
            idempotent_condition=Condition(_sql_index_exists, False),
            disable_statement_timeout=True,
        ),
        PGShareUpdateExclusive(
            "REINDEX INDEX CONCURRENTLY %(name)s",
            idempotent_condition=Condition(_sql_index_valid, False, idempotent_mode_only=True),
            disable_statement_timeout=True,
        ),
        PGAccessExclusive(
            "ALTER TABLE %(table)s ADD CONSTRAINT %(name)s PRIMARY KEY USING INDEX %(name)s",
            idempotent_condition=Condition(_sql_constraint_exists, False),
        ),
    )
    sql_delete_pk = PGAccessExclusive(
        PostgresDatabaseSchemaEditor.sql_delete_pk,
        idempotent_condition=Condition(_sql_constraint_exists, True),
    )

    sql_create_index = MultiStatementSQL(
        PGShareUpdateExclusive(
            PostgresDatabaseSchemaEditor.sql_create_index_concurrently,
            idempotent_condition=Condition(_sql_index_exists, False),
            disable_statement_timeout=True,
        ),
        PGShareUpdateExclusive(
            "REINDEX INDEX CONCURRENTLY %(name)s",
            idempotent_condition=Condition(_sql_index_valid, False, idempotent_mode_only=True),
            disable_statement_timeout=True,
        ),
    )
    sql_create_index_concurrently = MultiStatementSQL(
        PGShareUpdateExclusive(
            PostgresDatabaseSchemaEditor.sql_create_index_concurrently,
            idempotent_condition=Condition(_sql_index_exists, False),
            disable_statement_timeout=True,
        ),
        PGShareUpdateExclusive(
            "REINDEX INDEX CONCURRENTLY %(name)s",
            idempotent_condition=Condition(_sql_index_valid, False, idempotent_mode_only=True),
            disable_statement_timeout=True,
        ),
    )
    if django.VERSION[:2] >= (5, 0):
        sql_create_unique_index = MultiStatementSQL(
            PGShareUpdateExclusive(
                "CREATE UNIQUE INDEX CONCURRENTLY %(name)s ON %(table)s "
                "(%(columns)s)%(include)s%(nulls_distinct)s%(condition)s",
                idempotent_condition=Condition(_sql_index_exists, False),
                disable_statement_timeout=True,
            ),
            PGShareUpdateExclusive(
                "REINDEX INDEX CONCURRENTLY %(name)s",
                idempotent_condition=Condition(_sql_index_valid, False, idempotent_mode_only=True),
                disable_statement_timeout=True,
            ),
        )
    else:
        sql_create_unique_index = MultiStatementSQL(
            PGShareUpdateExclusive(
                "CREATE UNIQUE INDEX CONCURRENTLY %(name)s ON %(table)s "
                "(%(columns)s)%(include)s%(condition)s",
                idempotent_condition=Condition(_sql_index_exists, False),
                disable_statement_timeout=True,
            ),
            PGShareUpdateExclusive(
                "REINDEX INDEX CONCURRENTLY %(name)s",
                idempotent_condition=Condition(_sql_index_valid, False, idempotent_mode_only=True),
                disable_statement_timeout=True,
            ),
        )
    sql_delete_index = PGShareUpdateExclusive("DROP INDEX CONCURRENTLY IF EXISTS %(name)s")
    sql_delete_index_concurrently = PGShareUpdateExclusive(
        PostgresDatabaseSchemaEditor.sql_delete_index_concurrently
    )

    sql_alter_table_comment = PGShareUpdateExclusive(PostgresDatabaseSchemaEditor.sql_alter_table_comment)
    sql_alter_column_comment = PGShareUpdateExclusive(PostgresDatabaseSchemaEditor.sql_alter_column_comment)

    _sql_column_not_null = MultiStatementSQL(
        PGAccessExclusive(
            "ALTER TABLE %(table)s ADD CONSTRAINT %(name)s CHECK (%(column)s IS NOT NULL) NOT VALID",
            idempotent_condition=Condition(_sql_constraint_exists, False),
        ),
        PGShareUpdateExclusive(
            "ALTER TABLE %(table)s VALIDATE CONSTRAINT %(name)s",
            disable_statement_timeout=True,
        ),
        PGAccessExclusive("ALTER TABLE %(table)s ALTER COLUMN %(column)s SET NOT NULL"),
        PGAccessExclusive(
            "ALTER TABLE %(table)s DROP CONSTRAINT %(name)s",
            idempotent_condition=Condition(_sql_constraint_exists, True),
        ),
    )

    _sql_get_table_constraints_introspection = r"""
        SELECT
            c.conname,
            c.contype,
            c.conrelid::regclass::text,
            c.confrelid::regclass::text,
            array(
                SELECT attname
                FROM unnest(c.conkey) WITH ORDINALITY cols(colid, arridx)
                JOIN pg_attribute AS ca ON cols.colid = ca.attnum
                WHERE ca.attrelid = c.conrelid
                ORDER BY cols.arridx
            ),
            array(
                SELECT attname
                FROM unnest(c.confkey) WITH ORDINALITY cols(colid, arridx)
                JOIN pg_attribute AS ca ON cols.colid = ca.attnum
                WHERE ca.attrelid = c.confrelid
                ORDER BY cols.arridx
            )
        FROM pg_constraint AS c
        WHERE c.conrelid::regclass::text = %s
        OR c.confrelid::regclass::text = %s
        ORDER BY c.conrelid::regclass::text, c.conname
    """
    _sql_get_index_introspection = r"""
        SELECT
            i.indexrelid::regclass::text,
            i.indrelid::regclass::text,
            array(
                SELECT a.attname
                FROM (
                    SELECT unnest(i.indkey)
                    UNION
                    SELECT unnest(regexp_matches(i.indexprs::text, ':varattno (\d+)', 'g'))::int
                    UNION
                    SELECT unnest(regexp_matches(i.indpred::text, ':varattno (\d+)', 'g'))::int
                ) cols(varattno)
                INNER JOIN pg_attribute AS a ON cols.varattno = a.attnum
                WHERE a.attrelid = i.indrelid
            )
        FROM pg_index i
        LEFT JOIN pg_constraint c ON i.indexrelid = c.conindid
        WHERE indrelid::regclass::text = %s
        AND c.conindid IS NULL
        ORDER BY i.indrelid::regclass::text, i.indexrelid::regclass::text
    """

    _varchar_type_regexp = re.compile(r'^varchar\((?P<max_length>\d+)\)$')
    _numeric_type_regexp = re.compile(r'^numeric\((?P<precision>\d+), *(?P<scale>\d+)\)$')

    @property
    def sql_alter_column_no_default_null(self):
        pass

    @property
    def sql_alter_column_no_default(self):
        pass

    def __init__(self, connection, collect_sql=False, atomic=True):
        # Disable atomic transactions as it can be reason of downtime or deadlock
        # in case if you combine many operation in one migration module.
        super().__init__(connection, collect_sql=collect_sql, atomic=False)

        # Avoid using DUMMY_SQL in combined alters
        connection.features.supports_combined_alters = False

        # Get settings with defaults
        self.LOCK_TIMEOUT = getattr(settings, "ZERO_DOWNTIME_MIGRATIONS_LOCK_TIMEOUT", None)
        self.STATEMENT_TIMEOUT = getattr(settings, "ZERO_DOWNTIME_MIGRATIONS_STATEMENT_TIMEOUT", None)
        self.FLEXIBLE_STATEMENT_TIMEOUT = getattr(
            settings, "ZERO_DOWNTIME_MIGRATIONS_FLEXIBLE_STATEMENT_TIMEOUT", False)
        self.RAISE_FOR_UNSAFE = getattr(settings, "ZERO_DOWNTIME_MIGRATIONS_RAISE_FOR_UNSAFE", False)
        self.DEFERRED_SQL = getattr(settings, "ZERO_DOWNTIME_MIGRATIONS_DEFERRED_SQL", True)
        self.IDEMPOTENT_SQL = (
            getattr(settings, "ZERO_DOWNTIME_MIGRATIONS_IDEMPOTENT_SQL", False)
            if not collect_sql else
            False  # disable idempotent mode for sqlmigrate
        )
        self.KEEP_DEFAULT = getattr(settings, "ZERO_DOWNTIME_MIGRATIONS_KEEP_DEFAULT", False)
        if django.VERSION[:2] >= (5, 0) and hasattr(settings, 'ZERO_DOWNTIME_MIGRATIONS_KEEP_DEFAULT'):
            warnings.warn(
                'settings.ZERO_DOWNTIME_MIGRATIONS_KEEP_DEFAULT is not applicable for django 5.0+. '
                'Please remove this setting.',
                DeprecationWarning,
            )
            self.KEEP_DEFAULT = False
        self.EXPLICIT_CONSTRAINTS_DROP = getattr(settings, "ZERO_DOWNTIME_MIGRATIONS_EXPLICIT_CONSTRAINTS_DROP", True)

    def execute(self, sql, params=()):
        if sql is DUMMY_SQL:
            return
        statements = []
        if isinstance(sql, MultiStatementSQL):
            statements.extend(sql)
        elif isinstance(sql, Statement) and isinstance(sql.template, MultiStatementSQL):
            statements.extend(Statement(s, **sql.parts) for s in sql.template)
        else:
            statements.append(sql)
        for statement in statements:
            idempotent_condition = None
            if isinstance(statement, PGLock):
                use_timeouts = statement.use_timeouts
                disable_statement_timeout = statement.disable_statement_timeout
                idempotent_condition = statement.idempotent_condition
                statement = statement.sql
            elif isinstance(statement, Statement) and isinstance(statement.template, PGLock):
                use_timeouts = statement.template.use_timeouts
                disable_statement_timeout = statement.template.disable_statement_timeout
                if statement.template.idempotent_condition is not None:
                    idempotent_condition = statement.template.idempotent_condition % statement.parts
                statement = Statement(statement.template.sql, **statement.parts)
            else:
                use_timeouts = False
                disable_statement_timeout = False

            if not self._skip_applied(idempotent_condition):
                if use_timeouts:
                    with self._set_operation_timeout(self.STATEMENT_TIMEOUT, self.LOCK_TIMEOUT):
                        super().execute(statement, params)
                elif disable_statement_timeout and self.FLEXIBLE_STATEMENT_TIMEOUT:
                    with self._set_operation_timeout(self.ZERO_TIMEOUT):
                        super().execute(statement, params)
                else:
                    super().execute(statement, params)

    def _skip_applied(self, idempotent_condition: Condition) -> bool:
        if idempotent_condition is None:
            return False

        if not self.IDEMPOTENT_SQL:
            # in case of failure of creating indexes concurrently index will be created but will be invalid
            # for this case reindex statement added to recreate valid index in IDEMPOTENT_SQL mode
            # but if IDEMPOTENT_SQL mode is disabled we need to skip this extra reindex sql
            return idempotent_condition.idempotent_mode_only

        with self.connection.cursor() as cursor:
            cursor.execute(idempotent_condition.sql)
            exists = cursor.fetchone() is not None
            if idempotent_condition.exists:
                return not exists
            return exists

    @contextmanager
    def _set_operation_timeout(self, statement_timeout=None, lock_timeout=None):
        if self.collect_sql:
            previous_statement_timeout = self.ZERO_TIMEOUT
            previous_lock_timeout = self.ZERO_TIMEOUT
        else:
            with self.connection.cursor() as cursor:
                cursor.execute(self._sql_get_statement_timeout)
                previous_statement_timeout, = cursor.fetchone()
                cursor.execute(self._sql_get_lock_timeout)
                previous_lock_timeout, = cursor.fetchone()
        if statement_timeout is not None:
            self.execute(self._sql_set_statement_timeout % {"statement_timeout": statement_timeout})
        if lock_timeout is not None:
            self.execute(self._sql_set_lock_timeout % {"lock_timeout": lock_timeout})
        yield
        if statement_timeout is not None:
            self.execute(self._sql_set_statement_timeout % {"statement_timeout": previous_statement_timeout})
        if lock_timeout is not None:
            self.execute(self._sql_set_lock_timeout % {"lock_timeout": previous_lock_timeout})

    def _flush_deferred_sql(self):
        """As some alternative sql use deferred sql and deferred sql run after all operations in migration module
         so good idea to run deferred sql as soon as possible to provide similar as possible state
         between operations in migration module. But this approach can be reason of errors for some migrations.

         As only constraints creation placed in deferred sql
         it looks safe to keep standard django deferred sql run approach.

         # TODO: drop option to run deferred sql as soon as possible in future
         """
        pass

    def _get_constraints(self, cursor, model):
        pass

    def _get_indexes(self, cursor, model):
        pass

    def _drop_collect_sql_introspection_related_duplicates(self, drop_constraint_queries):
        """
            django internals use introspection to find related constraints and perform action if constraint exists
            dropping constraints before dropping table or column can duplicate same logic in django internals
            in this case for sqlmigrate drop constraint sql can be duplicated as no physical constraint drop perform
            so just remove constraint drop duplicates for sqlmigrate
        """
        pass

    def create_model(self, model):
        pass

    def delete_model(self, model):
        pass

    def alter_index_together(self, model, old_index_together, new_index_together):
        pass

    def alter_unique_together(self, model, old_unique_together, new_unique_together):
        pass

    def add_index(self, model, index, concurrently=False):
        pass

    def remove_index(self, model, index, concurrently=False):
        pass

    def add_constraint(self, model, constraint):
        pass

    def remove_constraint(self, model, constraint):
        pass

    def add_field(self, model, field):
        pass

    def remove_field(self, model, field):
        pass

    def alter_field(self, model, old_field, new_field, strict=False):
        pass

    def alter_db_table(self, model, old_db_table, new_db_table):
        # Disregard cases where db_table is unchanged
        pass

    def alter_db_tablespace(self, model, old_db_tablespace, new_db_tablespace):
        pass

    def alter_db_table_comment(self, model, old_db_table_comment, new_db_table_comment):
        pass

    def _rename_field_sql(self, table, old_field, new_field, new_type):
        pass

    def _has_db_default(self, field):
        pass

    def _add_column_not_null(self, model, field):
        pass

    def _add_column_primary_key(self, model, field):
        pass

    def _add_column_unique(self, model, field):
        pass

    def _patched_iter_column_sql(
        self, column_db_type, params, model, field, field_db_params, include_default
    ):
        pass

    def _iter_column_sql(
            self, column_db_type, params, model, field, field_db_params, include_default
    ):
        pass

    def _alter_column_set_not_null(self, model, new_field):
        pass

    def _alter_column_drop_not_null(self, model, new_field):
        pass

    def _alter_column_null_sql(self, model, old_field, new_field):
        pass

    def _immediate_type_cast(self, old_type, new_type):
        pass

    def _alter_column_type_sql(self, model, old_field, new_field, new_type, old_collation, new_collation):
        pass


class DatabaseSchemaEditor(DatabaseSchemaEditorMixin, PostgresDatabaseSchemaEditor):
    pass
