FROM python:3.11-slim
ENV TZ=Asia/Shanghai
WORKDIR /app
COPY hv_panel.py items_zh.json config.example.json README.md ./
RUN cp config.example.json config.json
EXPOSE 18085
CMD ["python3", "/app/hv_panel.py"]
