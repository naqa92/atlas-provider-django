import ast
import inspect
from enum import Enum

from django.apps import apps
from django.core.management.base import BaseCommand
from django.db.backends.sqlite3.base import DatabaseWrapper as Sqlite3DatabaseWrapper
from django.db.backends.sqlite3.schema import DatabaseSchemaEditor as SqliteSchemaEditor


class Dialect(str, Enum):
    mysql = "mysql"
    mariadb = "mariadb"
    sqlite = "sqlite"
    postgresql = "postgresql"
    mssql = "mssql"

    def __str__(self):
        return self.value


class MockSqliteSchemaEditor(SqliteSchemaEditor):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

    def __enter__(self):
        # Running the __enter__ method of the grandparent class.
        return super(SqliteSchemaEditor, self).__enter__()

    def __exit__(self, exc_type, exc_value, traceback):
        # Running the __exit__ method of the grandparent class.
        return super(SqliteSchemaEditor, self).__exit__(exc_type, exc_value, traceback)


# Returns the database connection wrapper for the given dialect.
# Mocks some methods in order to get the sql statements without db connection.
def get_connection_by_dialect(dialect):
    conn = None
    match dialect:
        case Dialect.sqlite:
            conn = Sqlite3DatabaseWrapper({
                "ENGINE": "django.db.backends.sqlite3",
            }, "sqlite3")
            conn.SchemaEditorClass = MockSqliteSchemaEditor
        case Dialect.postgresql:
            from django.db.backends.postgresql.base import DatabaseWrapper as PGDatabaseWrapper
            from django.db.backends.postgresql.schema import DatabaseSchemaEditor as PGDatabaseSchemaEditor

            class MockPGDatabaseSchemaEditor(PGDatabaseSchemaEditor):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, **kwargs)

                def execute(self, sql, params=()):
                    return super(PGDatabaseSchemaEditor, self).execute(sql, params)

            conn = PGDatabaseWrapper({
                "ENGINE": "django.db.backends.postgresql",
            }, "postgresql")
            conn.SchemaEditorClass = MockPGDatabaseSchemaEditor
        case Dialect.mysql:
            from django.db.backends.mysql.base import DatabaseWrapper as MySQLDatabaseWrapper
            from django.db.backends.mysql.schema import DatabaseSchemaEditor as MySQLDatabaseSchemaEditor
            from django.db.backends.mysql.features import DatabaseFeatures as MySQLDatabaseFeatures

            class MockMySQLDatabaseSchemaEditor(MySQLDatabaseSchemaEditor):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, **kwargs)

                # Override the method of MySQLDatabaseSchemaEditor since it checks the storage engine.
                # We assume that the storage engine is InnoDB.
                def _field_should_be_indexed(self, model, field):
                    if not super(MySQLDatabaseSchemaEditor, self)._field_should_be_indexed(model, field):
                        return False
                    if field.get_internal_type() == "ForeignKey" and field.db_constraint:
                        return False
                    return not self._is_limited_data_type(field)

                def _supports_limited_data_type_defaults(self):
                    return True

            class MockMySQLDatabaseFeatures(MySQLDatabaseFeatures):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, **kwargs)

                def has_native_uuid_field(self):
                    return False

                def _mysql_storage_engine(self):
                    return "InnoDB"

            conn = MySQLDatabaseWrapper({
                "ENGINE": "django.db.backends.mysql",
            }, "mysql")
            conn.SchemaEditorClass = MockMySQLDatabaseSchemaEditor
            conn.features = MockMySQLDatabaseFeatures(conn)
        case Dialect.mariadb:
            from django.db.backends.mysql.base import DatabaseWrapper as MySQLDatabaseWrapper
            from django.db.backends.mysql.schema import DatabaseSchemaEditor as MySQLDatabaseSchemaEditor
            from django.db.backends.mysql.features import DatabaseFeatures as MySQLDatabaseFeatures

            class MockMySQLDatabaseSchemaEditor(MySQLDatabaseSchemaEditor):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, **kwargs)

                # Override the method of MySQLDatabaseSchemaEditor since it checks the storage engine.
                # We assume that the storage engine is InnoDB.
                def _field_should_be_indexed(self, model, field):
                    if not super(MySQLDatabaseSchemaEditor, self)._field_should_be_indexed(model, field):
                        return False
                    if field.get_internal_type() == "ForeignKey" and field.db_constraint:
                        return False
                    return not self._is_limited_data_type(field)

                def _supports_limited_data_type_defaults(self):
                    return True

            class MockMariaDBDatabaseFeatures(MySQLDatabaseFeatures):
                def __init__(self, *args, **kwargs):
                    super().__init__(*args, **kwargs)

                def has_native_uuid_field(self):
                    return True

            conn = MySQLDatabaseWrapper({
                "ENGINE": "django.db.backends.mysql",
            }, "mysql")
            conn.SchemaEditorClass = MockMySQLDatabaseSchemaEditor
            conn.features = MockMariaDBDatabaseFeatures(conn)
        case Dialect.mssql:
            # import dynamically to avoid unixodbc not installed error on mac os for other dialects
            from mssql.base import DatabaseWrapper as MSSQLDatabaseWrapper
            conn = MSSQLDatabaseWrapper({
                "ENGINE": "mssql",
                "OPTIONS": {},
            }, "mssql")
    return conn


class Command(BaseCommand):
    help = "Import Django migrations into Atlas"

    def add_arguments(self, parser):
        parser.add_argument("--dialect", type=Dialect, choices=list(Dialect),
                            help="The database dialect to use, Default: mysql",
                            default=Dialect.mysql)
        parser.add_argument("--apps", nargs="+", help="List of apps to get ddl for.")

    def handle(self, *args, **options):
        dialect = options.get("dialect", Dialect.sqlite)
        selected_apps = options.get("apps", None)
        pos_directives = self.generate_pos_directives(selected_apps)
        ddl = self.get_ddl(dialect, selected_apps)
        return pos_directives + "\n\n" + ddl

    # Generate the position directives for the models in the selected apps.
    def generate_pos_directives(self, selected_apps):
        directives = []
        for model in apps.get_models():
            app_label = model._meta.app_label
            if selected_apps and app_label not in selected_apps:
                continue
            try:
                file_path = inspect.getfile(model)
            except TypeError:
                continue
            with open(file_path, "r") as f:
                source = f.read()
            tree = ast.parse(source, filename=file_path)

            class ModelVisitor(ast.NodeVisitor):
                def visit_ClassDef(self, node):
                    if node.name == model.__name__:
                        start_line = node.lineno
                        col = node.col_offset
                        end_line = getattr(node, "end_lineno", "?")
                        end_col = getattr(node, "end_col_offset", "?")
                        table_name = model._meta.db_table
                        directive = f"-- atlas:pos {table_name}[type=table] {file_path}:{start_line}:{col+1}-{end_line}:{end_col+1}"
                        directives.append(directive)
                    self.generic_visit(node)

            ModelVisitor().visit(tree)
        return "\n".join(directives)

    # Generate DDL by calling create_model() directly on each model.
    # This replaces the previous MigrationAutodetector + sqlmigrate pipeline
    # which broke on Django 6.0 due to M2M through-table resolution issues.
    def get_ddl(self, dialect, selected_apps):
        conn = get_connection_by_dialect(dialect)
        with conn.schema_editor(collect_sql=True, atomic=False) as editor:
            for model in apps.get_models():
                if selected_apps and model._meta.app_label not in selected_apps:
                    continue
                if not model._meta.managed or model._meta.proxy:
                    continue
                try:
                    editor.create_model(model)
                except Exception as e:
                    self.stderr.write(
                        f"failed to generate DDL for {model._meta.label}: {e}"
                    )
                    exit(1)
            stmts = list(editor.collected_sql)
            stmts += [str(s) for s in editor.deferred_sql]
        return "\n".join(f"{str(s).rstrip(';')};" for s in stmts if str(s).strip())
