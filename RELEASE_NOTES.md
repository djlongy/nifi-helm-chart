# Enhancements
* Scrape every node's metrics with the Prometheus Operator, in either of two ways. Both verify TLS host names, and both are off by default. See [Monitoring with Prometheus](README.md#monitoring-with-prometheus).
  * `metrics.prometheus.podMonitor`: scrapes each pod directly at its cluster DNS name. cert-manager issues and renews a client certificate for Prometheus, with its own key and identity.
  * `metrics.prometheus.ingressMonitor`: scrapes through the existing metrics Ingress or `HTTPRoute`, trusting a CA you choose.
* `metrics.prometheus.createUser` adds the Prometheus identity to the users of a new NiFi cluster, without any permissions.

# Notes
* The client certificate doesn't give Prometheus access to NiFi. Grant its identity the `view the user interface` policy. See the [README](README.md#scraping-pods-directly-podmonitor).

**Full Changelog**: https://github.com/gradata-systems/nifi-helm-chart/compare/v1.1.0...v1.2.0
