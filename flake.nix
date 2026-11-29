{
  description = "Find, download and install Windows Update driver bundles and device-tree firmware on Linux";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  };

  outputs =
    { self, nixpkgs }:
    let
      systems = [
        "aarch64-linux"
        "x86_64-linux"
        "aarch64-darwin"
        "x86_64-darwin"
      ];
      forAllSystems = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});

      mkWudrivers =
        pkgs:
        pkgs.python3Packages.buildPythonApplication {
          pname = "wudrivers";
          version = "0.2.1";
          pyproject = true;
          src = self;

          build-system = [ pkgs.python3Packages.setuptools ];

          makeWrapperArgs = [
            "--prefix"
            "PATH"
            ":"
            (pkgs.lib.makeBinPath [
              pkgs.cabextract
              pkgs.zstd
            ])
          ];

          doCheck = true;
          checkPhase = ''
            runHook preCheck
            PYTHONPATH=src ${pkgs.python3.interpreter} -m unittest discover -s tests -v
            runHook postCheck
          '';

          meta = with pkgs.lib; {
            description = "Download Windows Update driver bundles and install device-tree firmware";
            homepage = "https://github.com/birkskyum/wudrivers";
            license = licenses.mit;
            mainProgram = "wudrivers";
            platforms = platforms.unix;
          };
        };
    in
    {
      overlays.default = final: _prev: {
        wudrivers = mkWudrivers final;
      };

      packages = forAllSystems (pkgs: rec {
        wudrivers = mkWudrivers pkgs;
        default = wudrivers;
      });

      apps = forAllSystems (pkgs: {
        default = {
          type = "app";
          program = "${self.packages.${pkgs.stdenv.hostPlatform.system}.default}/bin/wudrivers";
        };
      });

      checks = forAllSystems (pkgs: {
        wudrivers = self.packages.${pkgs.stdenv.hostPlatform.system}.wudrivers;
      });

      devShells = forAllSystems (pkgs: {
        default = pkgs.mkShell {
          packages = [
            pkgs.python3
            pkgs.cabextract
            pkgs.zstd
          ];
        };
      });
    };
}
