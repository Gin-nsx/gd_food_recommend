# 增量迁移脚本（可重复执行）：为「首次使用偏好引导」补充 users 字段
#   pref_onboarded  是否已看过首次偏好引导（0 未看过 / 1 已保存或已跳过）
# 已有正向偏好的老用户视为已完成引导，避免再次弹引导卡片。
# 用法：python migrate_v5.py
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
        if not column_exists(cursor, 'users', 'pref_onboarded'):
            cursor.execute("""
                ALTER TABLE users
                ADD COLUMN pref_onboarded TINYINT(1) NOT NULL DEFAULT 0
                COMMENT '是否已看过首次偏好引导（保存或跳过）'
                AFTER pref_tastes
            """)
            print("✅ users.pref_onboarded 已添加")
        else:
            print("• users.pref_onboarded 已存在，跳过")

        # 1) 主动填过正向偏好的用户：显然已经不需要引导
        cursor.execute("""
            UPDATE users SET pref_onboarded = 1
            WHERE (pref_cuisines IS NOT NULL AND pref_cuisines <> '')
               OR (pref_tastes IS NOT NULL AND pref_tastes <> '')
        """)
        n_prefs = cursor.rowcount
        # 2) 已有评分/收藏/点赞/评论/浏览的老用户（含 mock 与演示账号）：
        #    他们早已不是「新用户」，不该在第一次打开推荐页时被首次引导打扰
        cursor.execute("""
            UPDATE users u SET u.pref_onboarded = 1
            WHERE u.pref_onboarded = 0
              AND (
                EXISTS (SELECT 1 FROM ratings r WHERE r.user_id = u.id)
                OR EXISTS (SELECT 1 FROM favorites f WHERE f.user_id = u.id)
                OR EXISTS (SELECT 1 FROM likes l WHERE l.user_id = u.id)
                OR EXISTS (SELECT 1 FROM comments c WHERE c.user_id = u.id)
                OR EXISTS (SELECT 1 FROM histories h WHERE h.user_id = u.id)
              )
        """)
        n_active = cursor.rowcount
        print(f"✅ 已将 {n_prefs} 名已填偏好的用户、{n_active} 名已有行为的老用户标记为已完成引导")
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
