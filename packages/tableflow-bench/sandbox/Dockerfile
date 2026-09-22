# Supply a reviewed digest-pinned Python 3.13 base at build time.
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
RUN command -v timeout
RUN python -m pip install --no-cache-dir \
    pandas==3.0.3 scipy==1.18.1 scikit-learn==1.9.0
USER 65534:65534
WORKDIR /tmp
CMD ["python", "--version"]
