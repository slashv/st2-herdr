{
  description = "ST2 operating and reviewed-authoring surface for Herdr";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" "aarch64-darwin" "x86_64-darwin" ];
      forAllSystems = nixpkgs.lib.genAttrs systems;
    in {
      packages = forAllSystems (system:
        let pkgs = import nixpkgs { inherit system; };
        in {
          default = pkgs.stdenvNoCC.mkDerivation {
            pname = "st2-herdr";
            version = "0.2.0";
            src = self;
            nativeBuildInputs = [ pkgs.makeWrapper ];
            dontBuild = true;
            installPhase = ''
              runHook preInstall
              mkdir -p "$out/bin" "$out/lib/st2-herdr" "$out/share/st2-herdr"
              cp -r st2_herdr "$out/lib/st2-herdr/"
              cp st2-herdr "$out/lib/st2-herdr/entrypoint.py"
              cp -r plugin herdr-plugin.toml "$out/share/st2-herdr/"
              makeWrapper ${pkgs.python3}/bin/python "$out/bin/st2-herdr" \
                --add-flags "$out/lib/st2-herdr/entrypoint.py" \
                --prefix PYTHONPATH : "$out/lib/st2-herdr"
              runHook postInstall
            '';
          };
        });

      checks = forAllSystems (system:
        let pkgs = import nixpkgs { inherit system; };
        in {
          unit = pkgs.runCommand "st2-herdr-unit-tests" {
            nativeBuildInputs = [ pkgs.python3 ];
          } ''
            cp -r ${self} source
            chmod -R u+w source
            cd source
            python -m unittest discover -s tests -v
            touch "$out"
          '';
        });

      devShells = forAllSystems (system:
        let pkgs = import nixpkgs { inherit system; };
        in {
          default = pkgs.mkShell { packages = [ pkgs.python3 ]; };
        });
    };
}
