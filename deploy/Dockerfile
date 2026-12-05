# CarSense - ARM64 (or x86) image. Build:  docker build -t pitwall -f deploy/Dockerfile .
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends build-essential cmake git espeak-ng && rm -rf /var/lib/apt/lists/*
# Offline speech recognition (whisper.cpp) for push-to-talk questions
RUN git clone --depth 1 https://github.com/ggml-org/whisper.cpp /opt/whisper.cpp && cd /opt/whisper.cpp && \
    cmake -B build -DCMAKE_BUILD_TYPE=Release -DWHISPER_BUILD_TESTS=OFF && \
    cmake --build build -j2 --target whisper-server whisper-cli
ENV PATH=/opt/whisper.cpp/build/bin:$PATH
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && pip install --no-cache-dir llama-cpp-python && \
    python -c "import duckdb; duckdb.connect().execute('INSTALL httpfs')"   # crypto for the encrypted database
COPY . .
ENV PITWALL_DATA=/app/data
EXPOSE 8000
CMD ["python", "-m", "pitwall.app", "--host", "0.0.0.0"]
