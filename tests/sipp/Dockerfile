# SIPp from Debian's sip-tester package, for running tests/sipp/run.sh where sipp is not installed.
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends sip-tester && rm -rf /var/lib/apt/lists/*
ENTRYPOINT ["sipp"]
