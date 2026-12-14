{
  description = "Send Codex, Claude Code, and Antigravity turn notifications to ServerChan and WeCom";

  inputs = {
    nixpkgs.url = "github:nixos/nixpkgs/nixos-unstable";

    pyproject-nix = {
      url = "github:pyproject-nix/pyproject.nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    uv2nix = {
      url = "github:pyproject-nix/uv2nix";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.pyproject-nix.follows = "pyproject-nix";
    };

    pyproject-build-systems = {
      url = "github:pyproject-nix/build-system-pkgs";
      inputs.nixpkgs.follows = "nixpkgs";
      inputs.pyproject-nix.follows = "pyproject-nix";
      inputs.uv2nix.follows = "uv2nix";
    };
  };

  outputs = {
    self,
    nixpkgs,
    pyproject-nix,
    uv2nix,
    pyproject-build-systems,
  }: let
    systems = ["x86_64-linux" "aarch64-linux" "aarch64-darwin"];
    each-system = nixpkgs.lib.genAttrs systems;
    workspace = uv2nix.lib.workspace.loadWorkspace {workspaceRoot = self;};
    workspace-overlay = workspace.mkPyprojectOverlay {sourcePreference = "wheel";};
    project = pyproject-nix.lib.project.loadPyproject {projectRoot = self;};
    name = project.pyproject.project.name;

    mk-python-set = {
      pkgs,
      python ? pkgs.python314,
    }:
      (pkgs.callPackage pyproject-nix.build.packages {inherit python;}).overrideScope (
        pkgs.lib.composeManyExtensions [
          pyproject-build-systems.overlays.wheel
          workspace-overlay
          (final: prev: {
            ${name} = prev.${name}.overrideAttrs (old: {
              uvBuildFlags = (old.uvBuildFlags or []) ++ ["--force-pep517"];
              nativeBuildInputs = (old.nativeBuildInputs or []) ++ final.resolveBuildSystem {uv-build = [];};
            });
          })
        ]
      );

    mk-package = {
      pkgs,
      python ? pkgs.python314,
    }: let
      python-set = mk-python-set {inherit pkgs python;};
      environment = python-set.mkVirtualEnv "${name}-env" {${name} = [];};
      application =
        ((pkgs.callPackages pyproject-nix.build.util {}).mkApplication {
          package = python-set.${name};
          venv = environment;
        }).overrideAttrs (old: {
          nativeBuildInputs = (old.nativeBuildInputs or []) ++ [pkgs.installShellFiles];
          postInstall =
            (old.postInstall or "")
            + ''
              installShellCompletion --zsh ${./_agent-notify}
            '';
          meta =
            (old.meta or {})
            // project.renderers.meta {}
            // {mainProgram = "agent-notify";};
          passthru =
            (old.passthru or {})
            // {
              python-env = environment;
              tests = {
                build = application;
                imports = pkgs.runCommand "${name}-imports" {} ''
                  ${environment}/bin/python -c 'import agent_notify'
                  touch "$out"
                '';
                unit = pkgs.runCommand "${name}-unit-tests" {} ''
                  export PYTHONDONTWRITEBYTECODE=1
                  ${environment}/bin/python -m unittest discover -s ${./tests}
                  touch "$out"
                '';
              };
            };
        });
    in
      application;
  in {
    lib = {
      mkPythonSet = mk-python-set;
      mkPackage = mk-package;
    };

    packages = each-system (system: let
      pkg = mk-package {pkgs = nixpkgs.legacyPackages.${system};};
    in {
      default = pkg;
      agent-notify = pkg;
    });

    apps = each-system (system: let
      pkg = self.packages.${system}.default;
    in {
      default = {
        type = "app";
        meta = pkg.meta;
        program = "${pkg}/bin/agent-notify";
      };
    });

    checks = each-system (system: let
      pkgs = nixpkgs.legacyPackages.${system};
      pkg = self.packages.${system}.default;
    in
      pkg.passthru.tests
      // {
        uv-lock = pkgs.runCommand "${name}-uv-lock" {nativeBuildInputs = [pkgs.uv];} ''
          export UV_CACHE_DIR="$TMPDIR/uv-cache"
          export UV_PYTHON_DOWNLOADS=never
          cd ${self}
          uv lock --check --offline --python ${pkgs.python314}/bin/python
          touch "$out"
        '';
      });

    devShells = each-system (system: let
      pkgs = nixpkgs.legacyPackages.${system};
    in {
      default = pkgs.mkShell {
        packages = [pkgs.uv pkgs.python314 pkgs.ruff pkgs.ty];
        UV_PYTHON = pkgs.python314.interpreter;
        UV_PYTHON_DOWNLOADS = "never";
      };
    });

    formatter = each-system (system: let
      pkgs = nixpkgs.legacyPackages.${system};
      python-format = pkgs.writeShellApplication {
        name = "python-format";
        runtimeInputs = [pkgs.ruff];
        text = ''
          ruff check --fix-only "$@"
          ruff format "$@"
        '';
      };
      treefmt-config = (pkgs.formats.toml {}).generate "treefmt.toml" {
        formatter = {
          nix = {
            command = "${pkgs.alejandra}/bin/alejandra";
            includes = ["*.nix"];
          };
          python = {
            command = "${python-format}/bin/python-format";
            includes = ["*.py"];
          };
        };
      };
    in
      pkgs.writeShellApplication {
        name = "repo-format";
        runtimeInputs = [pkgs.treefmt];
        text = ''
          exec treefmt --config-file ${treefmt-config} --tree-root "$PWD" "$@"
        '';
      });
  };
}
