#!/usr/bin/env python3
"""
SQLite to PostgreSQL Migration Script for one-api database
"""


import os
import sqlite3
import psycopg2
from psycopg2 import sql

# ==== 配置部分 ====
SQLITE_DB_PATH = os.environ.get("SQLITE_DB_PATH")
PG_DSN = os.environ.get("PG_DSN")


def map_sqlite_type(sqlite_type):
    """SQLite 类型映射到 PostgreSQL 类型"""
    t = sqlite_type.upper()
    if "JSON" in t:
        return "JSONB"
    elif "INT" in t:
        return "BIGINT"
    elif "CHAR" in t or "CLOB" in t or "TEXT" in t:
        return "TEXT"
    elif "REAL" in t or "FLOA" in t or "DOUB" in t:
        return "DOUBLE PRECISION"
    elif "BLOB" in t:
        return "BYTEA"
    elif "NUMERIC" in t:
        return "BOOLEAN"  # SQLite 中 numeric 通常用于存储布尔值
    elif "DECIMAL" in t:
        return "NUMERIC"
    else:
        return "TEXT"  # 默认


def migrate(sqlite_db, pg_conn):
    sqlite_cur = sqlite_db.cursor()
    pg_cur = pg_conn.cursor()

    # 获取所有表
    sqlite_cur.execute("SELECT name FROM sqlite_master WHERE type='table';")
    tables = [row[0] for row in sqlite_cur.fetchall() if row[0] != "sqlite_sequence"]

    for table in tables:
        print(f"正在迁移表: {table}")

        # === 获取表结构 ===
        sqlite_cur.execute(f"PRAGMA table_info({table});")
        columns_info = sqlite_cur.fetchall()
        # PRAGMA table_info 返回: cid, name, type, notnull, dflt_value, pk

        column_defs = []
        pk_columns = []
        serial_columns = []  # 只记录 BIGSERIAL 类型的主键列名
        bool_column_indices = []
        jsonb_column_indices = []

        # 先统计主键数量，判断是否为单列整数主键
        pk_count = sum(1 for col in columns_info if col[5])

        for cid, name, ctype, notnull, dflt_value, pk in columns_info:
            pg_type = map_sqlite_type(ctype)
            if pg_type == "BOOLEAN":
                bool_column_indices.append(cid)
            if pg_type == "JSONB":
                jsonb_column_indices.append(cid)
            if pg_type == "BYTEA" and any(kw in name.lower() for kw in ['json', 'info', 'config', 'data', 'meta']):
                pg_type = "JSONB"
                jsonb_column_indices.append(cid)

            # 只有单列整数主键才使用 BIGSERIAL
            if pk and pg_type == "BIGINT" and pk_count == 1:
                pg_type = "BIGSERIAL"
                serial_columns.append(name)

            col_def = f'"{name}" {pg_type}'
            if notnull and pg_type != "BIGSERIAL":
                col_def += " NOT NULL"
            if dflt_value is not None and pg_type != "BIGSERIAL":
                if dflt_value == '""':
                    dflt_value = "''"
                elif dflt_value.startswith('"') and dflt_value.endswith('"'):
                    dflt_value = "'" + dflt_value[1:-1] + "'"
                col_def += f" DEFAULT {dflt_value}"
            column_defs.append(col_def)
            if pk:
                pk_columns.append(f'"{name}"')

        if pk_columns:
            column_defs.append(f"PRIMARY KEY ({', '.join(pk_columns)})")

        create_table_sql = f'CREATE TABLE IF NOT EXISTS "{table}" ({", ".join(column_defs)});'
        pg_cur.execute(sql.SQL(create_table_sql))

        # === 插入数据 ===
        sqlite_cur.execute(f"SELECT * FROM {table};")
        rows = sqlite_cur.fetchall()
        column_names = [f'"{col[1]}"' for col in columns_info]  # 用双引号包裹列名
        if rows:
            import json
            from psycopg2.extras import Json

            # 转换布尔列和JSONB列的值
            def convert_row(row):
                row_list = list(row)
                for idx in bool_column_indices:
                    if row_list[idx] is not None:
                        row_list[idx] = bool(row_list[idx])
                for idx in jsonb_column_indices:
                    if row_list[idx] is not None:
                        val = row_list[idx]
                        # 如果是bytes类型，先解码为字符串
                        if isinstance(val, bytes):
                            val = val.decode('utf-8')
                        # 如果是字符串，解析为JSON对象后用Json包装
                        if isinstance(val, str):
                            try:
                                val = json.loads(val)
                            except json.JSONDecodeError:
                                pass  # 保持原值
                        row_list[idx] = Json(val)
                return tuple(row_list)

            converted_rows = [convert_row(row) for row in rows]
            placeholders = ", ".join(["%s"] * len(column_names))
            insert_sql = f'INSERT INTO "{table}" ({", ".join(column_names)}) VALUES ({placeholders})'
            pg_cur.executemany(insert_sql, converted_rows)

            # === 重置序列值 ===
            for col_name in serial_columns:
                seq_name = f"{table}_{col_name}_seq"
                reset_seq_sql = f"SELECT setval('\"{seq_name}\"', (SELECT MAX(\"{col_name}\") FROM \"{table}\"))"
                pg_cur.execute(reset_seq_sql)

        pg_conn.commit()

        # === 迁移索引 ===
        sqlite_cur.execute(f"PRAGMA index_list({table});")
        indexes = sqlite_cur.fetchall()
        # 返回: seq, name, unique, origin, partial
        for _, idx_name, unique, origin, partial in indexes:
            sqlite_cur.execute(f"PRAGMA index_info({idx_name});")
            idx_cols = [f'"{row[2]}"' for row in sqlite_cur.fetchall()]  # 用双引号包裹列名
            if not idx_cols:
                continue
            unique_sql = "UNIQUE" if unique else ""
            index_sql = f'CREATE {unique_sql} INDEX IF NOT EXISTS "{idx_name}" ON "{table}" ({", ".join(idx_cols)});'
            try:
                pg_cur.execute(index_sql)
            except Exception as e:
                print(f"  索引 {idx_name} 创建失败: {e}")
                pg_conn.rollback()

        # === 迁移外键 ===
        sqlite_cur.execute(f"PRAGMA foreign_key_list({table});")
        fkeys = sqlite_cur.fetchall()
        # 返回: id, seq, table, from, to, on_update, on_delete, match
        for _, _, ref_table, from_col, to_col, on_update, on_delete, match in fkeys:
            fk_name = f"fk_{table}_{from_col}_{ref_table}_{to_col}"
            fk_sql = (
                f'ALTER TABLE "{table}" ADD CONSTRAINT "{fk_name}" '
                f'FOREIGN KEY ("{from_col}") REFERENCES "{ref_table}" ("{to_col}") '
            )
            if on_update != "NO ACTION":
                fk_sql += f"ON UPDATE {on_update} "
            if on_delete != "NO ACTION":
                fk_sql += f"ON DELETE {on_delete} "
            try:
                pg_cur.execute(fk_sql)
            except Exception as e:
                print(f"  外键 {fk_name} 创建失败: {e}")
                pg_conn.rollback()

        pg_conn.commit()

    print("✅ 数据、主键、索引、外键迁移完成！")


def main():
    """CLI entrypoint for the migration tool."""
    if not SQLITE_DB_PATH:
        print("❌ 错误: 请设置环境变量 SQLITE_DB_PATH")
        return 1
    if not PG_DSN:
        print("❌ 错误: 请设置环境变量 PG_DSN")
        return 1

    # 连接 SQLite
    sqlite_db = sqlite3.connect(SQLITE_DB_PATH)
    sqlite_db.execute("PRAGMA foreign_keys=ON;")

    # 连接 PostgreSQL
    pg_conn = psycopg2.connect(PG_DSN)

    try:
        migrate(sqlite_db, pg_conn)
    finally:
        sqlite_db.close()
        pg_conn.close()

    return 0


if __name__ == "__main__":
    exit(main())
