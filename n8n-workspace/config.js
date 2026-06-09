// Shared FLUX API config — values from n8n-workspace/.env
// Imported into workflow Code nodes at deploy time.
module.exports = {
  FLUX_API_URL: 'http://192.168.80.248:8000',
  FLUX_BEARER_TOKEN: 'change-me-secret',
  FLUX_POLL_INTERVAL_MS: 3000,
  FLUX_POLL_MAX_ATTEMPTS: 120,
  N8N_WEBHOOK_BASE_URL: 'https://n8n-uet.izetmolla.com',
};
