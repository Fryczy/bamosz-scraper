# NixOS module: services.bamosz-proxy — the BAMOSZ proxy that Wealthfolio uses as a custom
# market-data provider (see README "Proxy provider for Wealthfolio").
#
# Two ways to run it:
#  * default: a hardened systemd service (DynamicUser) on listenAddress:port;
#  * container.enable: a container built by Nix (streamLayeredImage, no registry, no pulls) through
#    virtualisation.oci-containers, for when Wealthfolio runs in a container and should reach the
#    proxy by name on a shared container network (pass it in container.extraOptions).
# The module never picks the container runtime (oci-containers.backend); the host does.
#
# The provider entry in Wealthfolio and each fund's "Preferred provider" live in Wealthfolio's
# database and are set up there; the proxy holds no Wealthfolio credentials.
{ config, lib, pkgs, ... }:

let
  inherit (lib) mkEnableOption mkIf mkMerge mkOption types;
  cfg = config.services.bamosz-proxy;
  ccfg = cfg.container;
  containerDataDir = "/data";

  serveArgs = host: cacheDir: [
    "serve"
    "--host" host
    "--port" (toString cfg.port)
    "--cache-dir" cacheDir
    "--recheck-minutes" (toString cfg.recheckMinutes)
  ];

  environment = {
    BAMOSZ_ALLOWED_ISINS = lib.concatStringsSep " " cfg.allowedIsins;
    PYTHONUNBUFFERED = "1";
  };

  image = pkgs.dockerTools.streamLayeredImage {
    name = ccfg.name;
    config = {
      Entrypoint = [ (lib.getExe cfg.package) ];
      # Inside the container: listen on all its interfaces; the container network is the boundary
      Cmd = serveArgs "0.0.0.0" "${containerDataDir}/cache";
      Env = [ "SSL_CERT_FILE=${pkgs.cacert}/etc/ssl/certs/ca-bundle.crt" ];
    };
  };
in
{
  options.services.bamosz-proxy = {
    enable = mkEnableOption "the BAMOSZ market-data proxy for Wealthfolio";

    package = mkOption {
      type = types.package;
      default = pkgs.callPackage ./package.nix { };
      defaultText = lib.literalExpression "pkgs.callPackage ./package.nix { }";
      description = "bamosz-scraper package providing the `bamosz` command.";
    };

    listenAddress = mkOption {
      type = types.str;
      default = "127.0.0.1";
      description = "Address of the systemd service. Ignored with container.enable.";
    };

    port = mkOption {
      type = types.port;
      default = 8080;
      description = "Port the proxy listens on (inside the container with container.enable).";
    };

    allowedIsins = mkOption {
      type = types.listOf types.str;
      default = [ ];
      example = [ "HU0000702709" ];
      description = ''
        ISINs the proxy may fetch from bamosz.hu. Empty allows any; listing your funds keeps it
        from fetching for anything else that asks.
      '';
    };

    recheckMinutes = mkOption {
      type = types.ints.positive;
      default = 60;
      description = "When a fund's price is due but not yet published, ask BAMOSZ at most this often.";
    };

    container = {
      enable = mkEnableOption "running the proxy in a Nix-built OCI container instead of a systemd service";

      name = mkOption {
        type = types.str;
        default = "bamosz-proxy";
        description = "Container (and image) name; other containers on its network reach it by this name.";
      };

      uid = mkOption {
        type = types.int;
        default = 65534;
        description = "UID the container runs as; owns dataDir.";
      };

      gid = mkOption {
        type = types.int;
        default = 65534;
        description = "GID the container runs as; owns dataDir.";
      };

      dataDir = mkOption {
        type = types.str;
        default = "/var/lib/bamosz-proxy";
        description = "Host directory for the fund caches (safe to delete; rebuilt with one request per fund).";
      };

      extraOptions = mkOption {
        type = types.listOf types.str;
        default = [ ];
        example = [ "--network=wealthfolio" ];
        description = "Extra container runtime options, e.g. the network Wealthfolio is on.";
      };
    };
  };

  config = mkIf cfg.enable (mkMerge [
    (mkIf (!ccfg.enable) {
      systemd.services.bamosz-proxy = {
        description = "BAMOSZ market-data proxy for Wealthfolio";
        wantedBy = [ "multi-user.target" ];
        wants = [ "network-online.target" ];
        after = [ "network-online.target" ];
        inherit environment;
        serviceConfig = {
          ExecStart = lib.escapeShellArgs
            ([ (lib.getExe cfg.package) ] ++ serveArgs cfg.listenAddress "%S/bamosz-proxy/cache");
          DynamicUser = true;
          StateDirectory = "bamosz-proxy";
          Restart = "on-failure";
          RestartSec = 30;
          # Needs only outbound HTTPS and its listening socket
          CapabilityBoundingSet = "";
          NoNewPrivileges = true;
          ProtectSystem = "strict";
          ProtectHome = true;
          PrivateTmp = true;
          PrivateDevices = true;
          ProtectKernelTunables = true;
          ProtectKernelModules = true;
          ProtectControlGroups = true;
          RestrictAddressFamilies = [ "AF_INET" "AF_INET6" ];
          RestrictNamespaces = true;
          LockPersonality = true;
          MemoryDenyWriteExecute = true;
          SystemCallArchitectures = "native";
          SystemCallFilter = [ "@system-service" "~@privileged" ];
          MemoryMax = "256M";
        };
      };
    })

    (mkIf ccfg.enable {
      systemd.tmpfiles.rules = [
        "d ${ccfg.dataDir} 0750 ${toString ccfg.uid} ${toString ccfg.gid} -"
      ];

      virtualisation.oci-containers.containers.${ccfg.name} = {
        image = "${image.imageName}:${image.imageTag}";
        imageStream = image;
        pull = "never";
        autoStart = true;
        user = "${toString ccfg.uid}:${toString ccfg.gid}";
        volumes = [ "${ccfg.dataDir}:${containerDataDir}" ];
        inherit environment;
        # Only outbound HTTPS and answers on its network: read-only, no capabilities
        extraOptions = [
          "--read-only"
          "--cap-drop=ALL"
          "--security-opt=no-new-privileges"
          "--memory=128m"
        ] ++ ccfg.extraOptions;
      };
    })
  ]);
}
