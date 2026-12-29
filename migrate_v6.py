# 增量迁移脚本（可重复执行）：过敏与忌口隐藏开关拆分
#   hide_allergy  是否在首页隐藏含过敏食材的美食（推荐结果始终强制过滤过敏原）
#   hide_taboo    是否在首页和推荐里隐藏含忌口食材的美食
# 老字段 hide_risk 继续保留并同步为 hide_allergy OR hide_taboo，兼容旧客户端与旧用例。
# 已有 hide_risk=1 的用户迁移后两个开关都为 1，保持原来的行为不变。
# 用法：python migrate_v6.py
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
        added_allergy = False
        added_taboo = False

        if not column_exists(cursor, 'users', 'hide_allergy'):
            cursor.execute("""
                ALTER TABLE users
                ADD COLUMN hide_allergy TINYINT(1) NOT NULL DEFAULT 0
                COMMENT '是否在首页隐藏含过敏食材的美食'
                AFTER hide_risk
            """)
            added_allergy = True
            print("✅ users.hide_allergy 已添加")
        else:
            print("• users.hide_allergy 已存在，跳过")

        if not column_exists(cursor, 'users', 'hide_taboo'):
            cursor.execute("""
                ALTER TABLE users
                ADD COLUMN hide_taboo TINYINT(1) NOT NULL DEFAULT 0
                COMMENT '是否在首页和推荐隐藏含忌口食材的美食'
                AFTER hide_allergy
            """)
            added_taboo = True
            print("✅ users.hide_taboo 已添加")
        else:
            print("• users.hide_taboo 已存在，跳过")

        # 新加列时，把旧开关 hide_risk 的状态原样继承到两个新开关
        if added_allergy or added_taboo:
            cursor.execute("""
                UPDATE users SET hide_allergy = hide_risk, hide_taboo = hide_risk
                WHERE hide_risk = 1
            """)
            print(f"✅ 已将 {cursor.rowcount} 名原「隐藏含过敏/忌口」用户迁移为双开关")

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
