# StudyFlow 后端容器（可选；本机无 Docker，未实测）
#
# 构建（在仓库根）：
#   docker build -f deploy/Dockerfile -t studyflow-backend .
# 运行：
#   docker run -d -p 8000:8000 -v $(pwd)/deploy/data:/app/backend/data \
#     -e STUDYFLOW_BAILIAN_KEY=sk-xxx --name studyflow-backend studyflow-backend
#
# 注意：后端**没有任何 pip 依赖**（纯标准库），所以这里不装任何包。

FROM python:3.11-slim

WORKDIR /app

# 只拷后端（Android / demo 与容器无关）
COPY backend/ /app/backend/

ENV PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8000

# 数据目录（挂卷）
VOLUME ["/app/backend/data"]

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status==200 else 1)"

CMD ["python", "backend/server.py"]
