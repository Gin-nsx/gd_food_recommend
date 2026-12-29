# 生产/演示环境启动入口：使用 Waitress WSGI 服务器（Windows 与 Linux 通用）
#
# 与 `python app.py`（Flask 自带的开发服务器）相比：
#   - 不带调试器，不会把调试页面暴露给外部；
#   - 多线程处理请求，演示时多人同时打开也不会卡住；
#   - 性能更接近真实部署。
#
# 用法：
#   .venv\Scripts\python.exe serve.py                 # 默认 0.0.0.0:5000
#   set FLASK_PORT=8080 && .venv\Scripts\python.exe serve.py
# 生产环境建议用环境变量或 .env 传入 SECRET_KEY、DB_PASSWORD 等，不要用默认值。
import os

from waitress import serve

from app import app

HOST = os.environ.get('FLASK_HOST', '0.0.0.0')
PORT = int(os.environ.get('FLASK_PORT', '5000'))
THREADS = int(os.environ.get('WAITRESS_THREADS', '8'))

if __name__ == '__main__':
    print(f' * Waitress serving GD Food Recommend on http://{HOST}:{PORT} (threads={THREADS})')
    serve(app, host=HOST, port=PORT, threads=THREADS)
