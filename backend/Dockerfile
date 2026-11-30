# Recognizer Lambda image (Task 4). Build from backend/:
#   docker build -t lockmaxxing-recognizer .
# The model must exist first: python ../tools/download_model.py
FROM public.ecr.aws/lambda/python:3.12

# mediapipe's C bindings dlopen the GL/EGL/GLES stack at runtime (even in IMAGE
# mode), which the Lambda base image does not ship. Install the full mesa +
# libglvnd set so libEGL.so.1, libGLESv2.so.2 and their deps all resolve. gcc is
# needed to compile the cpufix LD_PRELOAD shim below.
RUN dnf install -y \
        mesa-libGL mesa-libEGL mesa-libGLES mesa-libGLU \
        libglvnd-glx libglvnd-egl libglvnd-gles libglvnd-opengl \
        gcc \
    && dnf clean all

# Compile the LD_PRELOAD shim that lets mediapipe's tcmalloc start in Lambda
# (see cpufix.c). Enabled via the LD_PRELOAD env var set on the function.
COPY cpufix.c .
RUN gcc -shared -fPIC -O2 -o ${LAMBDA_TASK_ROOT}/cpufix.so cpufix.c -ldl && rm cpufix.c

COPY requirements.txt .
# mediapipe depends on the GUI opencv-contrib-python, which needs libGL (absent
# in the Lambda base image). Swap it for the headless build of the same version.
RUN pip install --no-cache-dir -r requirements.txt \
    && pip uninstall -y opencv-contrib-python \
    && pip install --no-cache-dir opencv-contrib-python-headless==5.0.0.93

COPY recognizer/ ${LAMBDA_TASK_ROOT}/recognizer/
# Ensure the Lambda runtime user can read every file. The cloud build ships the
# source as a zip whose entries carry no Unix permission bits, so without this
# the files unpack mode 000 and import fails with PermissionError.
RUN chmod -R a+rX ${LAMBDA_TASK_ROOT}/recognizer
ENV GESTURE_MODEL_PATH=${LAMBDA_TASK_ROOT}/recognizer/models/gesture_recognizer.task

CMD ["recognizer.handler.handler"]
