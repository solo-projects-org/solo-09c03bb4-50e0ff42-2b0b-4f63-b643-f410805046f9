"""容器 / 本地启动入口：python wsgi.py

环境变量：
  DATUM_DB        SQLite 路径（容器内默认 /data/datum.db）
  SAMPLE_CSV      首次启动自动载入的样例 CSV
  UNIFIED_DATUM   查询页默认目标统一基准名
  HOST / PORT     监听地址与端口（默认 0.0.0.0:8000）
  FLASK_SECRET_KEY 会话密钥（生产请覆盖）
"""

import os

from app import create_app

app = create_app()

if __name__ == "__main__":
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    app.run(host=host, port=port, threaded=True, debug=False)
