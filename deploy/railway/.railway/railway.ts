import { defineRailway, project, service, volume } from "railway/iac";

// Replaces railway.json, which Railway stops reading on 2027-01-01.
// Railway does not read this file during a deploy: after a change here run
// `railway config plan`, then `railway config apply`.
// Everything in the project must be listed: what is missing here is deleted on
// apply, and daxagent-volume holds the database and all task files.
export default defineRailway(() => {
  const daxagentVolume = volume("daxagent-volume", { alerts: { usage: { "100": {}, "80": {}, "95": {} } }, allowOnlineResize: true, region: "us-west2", sizeMB: 5000 });
  const daxagent = service("daxagent", {
    build: { buildEnvironment: "V3", builder: "DOCKERFILE", dockerfilePath: "Dockerfile" },
    healthcheck: "/health",
    healthcheckTimeout: 300,
    replicas: { "us-west2": 1 },
    volumeMounts: { "/data": daxagentVolume },
  });

  return project("daxagent", {
    variables: { managed: false }, // keys stay on Railway only
    resources: [daxagent, daxagentVolume],
  });
});
