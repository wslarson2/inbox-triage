# hello-ala-wai

Smoke test for the [ala-wai-deploy](https://github.com/wslarson2/ala-wai-deploy)
pipeline, and the template for new apps.

- `ala-wai.toml`: how the platform should run and route it
- `compose.yaml`: how to build it (no published ports)
- `app.py`: a stdlib Python server with `/` and `/healthz`

Run locally: `docker compose up --build` then add `ports: ["8000:8000"]`
temporarily, or just `python app.py`.

Deployed at `https://<server>.ts.net/hello/` on every push to `main`.
