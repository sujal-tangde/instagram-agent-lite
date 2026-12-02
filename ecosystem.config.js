// pm2 process file:  pm2 start ecosystem.config.js && pm2 save
// Requires uv and ffmpeg on the server's PATH. No .env needed.
module.exports = {
  apps: [
    {
      name: "instagram-agent",
      cwd: __dirname,
      script: "uv",
      args: "run --extra transcribe instagram-agent --transport http --host 127.0.0.1 --port 8000",
      interpreter: "none",
      autorestart: true,
      max_restarts: 20,
      restart_delay: 3000,
      max_memory_restart: "2G",
      kill_timeout: 10000,
      time: true,
      env: {
        PYTHONUNBUFFERED: "1",
        // Your public HTTPS URL (the domain your nginx/Caddy proxies to port 8000).
        // Only needed for claude.ai / Claude Desktop connectors (OAuth); API tokens work without it.
        IG_PUBLIC_URL: "",
      },
    },
  ],
};
