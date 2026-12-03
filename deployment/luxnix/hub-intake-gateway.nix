{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.endoregHubIntake;
  gatewayUser = "endoreg-hub-intake";
  stageGroup = "endoreg-hub-stage";
  receiverUnit = "endoreg-hub-intake-receiver";
  socket = "/run/endoreg-hub-intake/receiver.sock";
  stage = "${cfg.runtimeRoot}/storage/hub_gateway_staging";
  gatewayRoot = pkgs.runCommand "endoreg-hub-intake-root" { } ''
    mkdir -p "$out"/{nix/store,stage,run/endoreg-hub-intake}
    touch "$out/run/endoreg-hub-intake/receiver.sock"
  '';
in
{
  options.services.endoregHubIntake = {
    enable = lib.mkEnableOption "the dedicated hub media intake listener";
    gatewayPackage = lib.mkOption { type = lib.types.package; };
    receiverExecutable = lib.mkOption {
      type = lib.types.str;
      description = "Absolute Gunicorn executable from the released LX-Annotate runtime environment.";
    };
    runtimeRoot = lib.mkOption {
      type = lib.types.str;
      description = "The existing encrypted central hub LX_RUNTIME_ROOT.";
    };
    encryptedMount = lib.mkOption {
      type = lib.types.str;
      description = "The existing required encrypted data mount containing the runtime root.";
    };
    receiverUser = lib.mkOption { type = lib.types.str; };
    receiverGroup = lib.mkOption { type = lib.types.str; };
    receiverEnvironmentFile = lib.mkOption {
      type = lib.types.str;
      description = "The production LX-Annotate service environment file.";
    };
    serverCertificate = lib.mkOption { type = lib.types.str; };
    serverKey = lib.mkOption { type = lib.types.str; };
    clientCertificateAuthority = lib.mkOption { type = lib.types.str; };
    listen = lib.mkOption { type = lib.types.str; };
    maxUploadBytes = lib.mkOption { type = lib.types.ints.positive; };
    maxConnections = lib.mkOption {
      type = lib.types.ints.between 1 256;
      default = 16;
    };
    uploadTimeout = lib.mkOption {
      type = lib.types.ints.between 1 86400;
      default = 21600;
    };
    handoffTimeout = lib.mkOption {
      type = lib.types.ints.between 1 86400;
      default = 3600;
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = cfg.receiverUser != gatewayUser && cfg.receiverUser != "root";
        message = "Hub intake requires distinct, unprivileged gateway and receiver service users.";
      }
      {
        assertion =
          lib.hasPrefix "/" cfg.encryptedMount
          && lib.hasPrefix ("${lib.removeSuffix "/" cfg.encryptedMount}/") stage;
        message = "Hub gateway staging must be below the configured encrypted mount.";
      }
    ];

    users.groups.${gatewayUser} = { };
    users.groups.${stageGroup} = { };
    users.users.${gatewayUser} = {
      isSystemUser = true;
      group = gatewayUser;
      extraGroups = [ stageGroup ];
    };

    systemd.tmpfiles.rules = [ "d ${stage} 2750 ${gatewayUser} ${stageGroup} -" ];

    systemd.sockets.${receiverUnit} = {
      wantedBy = [ "sockets.target" ];
      socketConfig = {
        ListenStream = socket;
        SocketUser = "root";
        SocketGroup = gatewayUser;
        SocketMode = "0620";
        DirectoryMode = "0755";
        RemoveOnStop = true;
      };
    };

    systemd.services.lx-annotate.environment.ENDOREG_HUB_GATEWAY_REQUIRED = "true";

    systemd.services.${receiverUnit} = {
      after = [ "lx-annotate.service" ];
      requires = [ "lx-annotate.service" ];
      partOf = [ "lx-annotate.service" ];
      unitConfig = {
        RequiresMountsFor = stage;
        ConditionPathIsMountPoint = cfg.encryptedMount;
      };
      environment = {
        DJANGO_SETTINGS_MODULE = "lx_annotate.settings.settings_prod";
        ENDOREG_HUB_GATEWAY_REQUIRED = "true";
        LX_RUNTIME_ROOT = cfg.runtimeRoot;
      };
      serviceConfig = {
        User = cfg.receiverUser;
        Group = cfg.receiverGroup;
        SupplementaryGroups = [ stageGroup ];
        EnvironmentFile = cfg.receiverEnvironmentFile;
        ExecStart = "${cfg.receiverExecutable} --workers 2 --timeout ${toString cfg.handoffTimeout} 'endoreg_db.views.media.hub.gateway_wsgi:make_application()'";
        NoNewPrivileges = true;
        PrivateTmp = true;
        ProtectHome = true;
        UMask = "0077";
      };
    };

    systemd.services.endoreg-hub-intake = {
      wantedBy = [ "multi-user.target" ];
      after = [
        "${receiverUnit}.socket"
        "systemd-tmpfiles-setup.service"
      ];
      requires = [ "${receiverUnit}.socket" ];
      unitConfig = {
        RequiresMountsFor = stage;
        ConditionPathIsMountPoint = cfg.encryptedMount;
      };
      environment = {
        ENDOREG_HUB_GATEWAY_LISTEN = cfg.listen;
        ENDOREG_HUB_GATEWAY_STAGING_DIR = "/stage";
        ENDOREG_HUB_GATEWAY_HANDOFF_SOCKET = socket;
        ENDOREG_HUB_GATEWAY_MAX_UPLOAD_BYTES = toString cfg.maxUploadBytes;
        ENDOREG_HUB_GATEWAY_MAX_CONNECTIONS = toString cfg.maxConnections;
        ENDOREG_HUB_GATEWAY_UPLOAD_TIMEOUT_SECONDS = toString cfg.uploadTimeout;
        ENDOREG_HUB_GATEWAY_HANDOFF_TIMEOUT_SECONDS = toString cfg.handoffTimeout;
      };
      serviceConfig = {
        ExecStart = "${cfg.gatewayPackage}/bin/endoreg-hub-gateway";
        Environment = [
          "ENDOREG_HUB_GATEWAY_SERVER_CERT_FILE=%d/server-cert"
          "ENDOREG_HUB_GATEWAY_SERVER_KEY_FILE=%d/server-key"
          "ENDOREG_HUB_GATEWAY_CLIENT_CA_FILE=%d/client-ca"
        ];
        LoadCredential = [
          "server-cert:${cfg.serverCertificate}"
          "server-key:${cfg.serverKey}"
          "client-ca:${cfg.clientCertificateAuthority}"
        ];
        User = gatewayUser;
        Group = gatewayUser;
        SupplementaryGroups = [ stageGroup ];
        RootDirectory = gatewayRoot;
        BindReadOnlyPaths = [
          "/nix/store"
          socket
        ];
        BindPaths = [ "${stage}:/stage" ];
        ReadWritePaths = [ "/stage" ];
        ProtectSystem = "strict";
        ProtectHome = true;
        NoNewPrivileges = true;
        PrivateDevices = true;
        RestrictAddressFamilies = [
          "AF_UNIX"
          "AF_INET"
          "AF_INET6"
        ];
        CapabilityBoundingSet = "";
        UMask = "0077";
        Restart = "on-failure";
        RestartSec = 5;
      };
    };
  };
}
