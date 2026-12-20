# Exposure service, stage 3

Build and start (pure Python standard library, no network needed at run time):

    docker build -t exposure-s3 stage-3
    docker run --rm -e PORT=8080 -p 8080:8080 exposure-s3

Check: `curl http://localhost:8080/health` returns 200.

State is kept in `$DATA_DIR` (default `/data`) as an fsynced journal, written before each
response is sent, so it survives a restart or kill of the container. To keep it across
`docker rm` as well, add `-v exposure-data:/data`.
