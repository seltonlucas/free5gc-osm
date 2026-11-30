# free5gc-osm
free5gc descriptors for osm

## Direct Helm deployment (no OSM)

`scripts/deploy-helm.sh` installs `packages/free5gc-1.1.7.tgz` on a microk8s node.
It uses the default-route interface as the ipvlan master for the N2/N3/N4/N6/N9
networks (override with `MASTER_IF`) and `values/mongodb-legacy-image.yaml`, because
`docker.io/bitnami/mongodb:7.0.9-debian-12-r4` no longer exists.

The UPF image `v4.0.0` needs the gtp5g kernel module at `>=0.9.5` and `<0.10.0`.
Keep the default `userPlaneArchitecture` (ulcl): the SMF configuration expects the
three UPFs it deploys.
