# 用户数据操作
import pymysql
from utils.db import get_db_connection
from werkzeug.security import generate_password_hash, check_password_hash


def find_user_by_username(username):
    """根据用户名查找用户"""
    conn = get_db_connection()
    cursor = conn.cursor(pymysql.cursors.DictCursor)
    cursor.execute("SELECT * FROM users WHERE username = %s", (username,))
    user = cursor.fetchone()
    cursor.close()
    conn.close()
    return user


def create_user(username, password, role='user', merchant_address=None,
                pref_cuisines='', pref_tastes=''):
    """创建新用户（普通用户/商家/管理员）

    pref_cuisines / pref_tastes：注册时可选填的正向口味偏好（逗号分隔），
    为空则存 NULL，不影响冷启动兜底逻辑。
    """
    conn = get_db_connection()
    cursor = conn.cursor()

    hashed_pw = generate_password_hash(password)

    if role == 'merchant':
        # 商家需要审核，状态为 pending
        sql = """
            INSERT INTO users (username, password, role, merchant_address, merchant_status, is_active)
            VALUES (%s, %s, %s, %s, 'pending', TRUE)
        """
        cursor.execute(sql, (username, hashed_pw, role, merchant_address))
    else:
        sql = """
            INSERT INTO users (username, password, role, is_active,
                               pref_cuisines, pref_tastes, pref_onboarded)
            VALUES (%s, %s, %s, TRUE, %s, %s, %s)
        """
        # 注册时已选偏好的视为完成引导；没选的首次进推荐页会收到引导卡片
        onboarded = 1 if (pref_cuisines or pref_tastes) else 0
        cursor.execute(sql, (username, hashed_pw, role,
                             pref_cuisines or None, pref_tastes or None, onboarded))

    conn.commit()
    user_id = cursor.lastrowid
    cursor.close()
    conn.close()
    return user_id


def check_password(user, raw_password):
    """验证密码是否正确"""
    return check_password_hash(user['password'], raw_password)