FROM python:3.12.12-slim

RUN apt-get update && apt-get install -y \
    fontconfig \
    git \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /workspace

COPY code_interpreter_requirements.txt .
RUN pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple/ \
    -r code_interpreter_requirements.txt

# fix font issue in matplotlib
COPY AlibabaPuHuiTi-3-45-Light.ttf /usr/share/fonts/truetype/
RUN fc-cache -fv

RUN python -c "import matplotlib.pyplot as plt; import matplotlib.font_manager as fm; fm._load_fontmanager(try_read_cache=False)"
