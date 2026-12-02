{
  description = "BAMOSZ (Hungarian fund prices) scraper and Wealthfolio market-data proxy";

  inputs.nixpkgs.url = "github:nixos/nixpkgs/nixos-26.05";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" "x86_64-darwin" "aarch64-darwin" ];
      forAll = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      packages = forAll (pkgs: rec {
        bamosz-scraper = pkgs.callPackage ./nix/package.nix { };
        default = bamosz-scraper;
      });

      # Builds the package with the importing system's nixpkgs (services.bamosz-proxy.package)
      nixosModules = rec {
        bamosz-proxy = ./nix/module.nix;
        default = bamosz-proxy;
      };
    };
}
