#docker run -d --gpus all --name flm-chat -it -v /data01/cloud-data/llm:/llm -p 7861:7861 -p 8501:8501 -e TZ="Asia/Shanghai" -e MODEL_ROOT_PATH='/llm/models' -e KB_ROOT_PATH='/llm/knowledges'  flm-chat:1.0.0-snapshot /bin/sh

FROM flm-chat:1.0.0-snapshot
MAINTAINER "KeStrong"<kestrong@foxmail.com>
LABEL authors="kesc"
ENV TZ="Asia/Shanghai"
ENV MODEL_ROOT_PATH='/llm/models' KB_ROOT_PATH='/llm/knowledges' EMBEDDING_DEVICE='auto' LLM_DEVICE='auto'
ENV FASTCHAT_WORKER_API_TIMEOUT=1200
ENV ARGS="-a"
ENV PROJECT_DIR="/llm/projects/gops-chat"
# RUN apt-get install -y libjpeg-dev libtiff-dev libwebp-dev libgl1-mesa-glx libgl1 libglx-mesa0 libglib2.0-0 libjpeg-dev libpng-dev zlib1g-dev
# RUN pip install -r ${PROJECT_DIR}/requirements.txt
COPY . ${PROJECT_DIR}/
CMD sh "${PROJECT_DIR}/boot-server-on-docker.sh"