# 增量迁移脚本（可重复执行）：为「正向口味偏好」补充 users 字段
#   pref_cuisines  偏好的菜系（12 个分类名，逗号分隔，最多 3 个）
#   pref_tastes    偏好的口味标签（清淡/鲜香/浓郁/香辣/酸甜/甜润/酥脆，逗号分隔，最多 3 个）
# 用法：python migrate_v4.py
import pymysql

from config import DB_CONFIG


def column_exists(cursor, table, column):
    cursor.execute("""
        SELECT COUNT(*) FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND COLUMN_NAME = %s
    """, (DB_CONFIG['database'], table, column))
    return cursor.fetchone()[0] > 0


def migrate():
    conn = pymysql.connect(**DB_CONFIG)
    cursor = conn.cursor()
    try:
        for col, comment in (
            ('pref_cuisines', '偏好菜系（分类名，逗号分隔，最多 3 个）'),
            ('pref_tastes', '偏好口味标签（逗号分隔，最多 3 个）'),
        ):
            if not column_exists(cursor, 'users', col):
                cursor.execute(f"""
                    ALTER TABLE users
                    ADD COLUMN {col} VARCHAR(255) DEFAULT NULL COMMENT %s
                    AFTER hide_risk
                """, (comment,))
                print(f"✅ users.{col} 已添加")
            else:
                print(f"• users.{col} 已存在，跳过")
        conn.commit()
    except Exception as exc:
        conn.rollback()
        print(f"❌ 迁移失败: {exc}")
        raise
    finally:
        cursor.close()
        conn.close()


if __name__ == '__main__':
    migrate()
