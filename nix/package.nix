# The bamosz CLI (scraper, proxy, Wealthfolio export) as a Python application.
{ lib, python3Packages }:

let
  root = ../.;
  # Only what the Python package and its tests need, so add-on or docs changes don't rebuild it
  src = lib.fileset.toSource {
    inherit root;
    fileset = lib.fileset.unions [ ../bamosz ../tests ../pyproject.toml ];
  };
in
python3Packages.buildPythonApplication {
  pname = "bamosz-scraper";
  inherit ((lib.importTOML ../pyproject.toml).project) version;
  pyproject = true;
  inherit src;

  build-system = [ python3Packages.setuptools ];
  dependencies = [ python3Packages.holidays ];

  # The suite runs fake BAMOSZ/Wealthfolio servers on loopback: no internet needed
  nativeCheckInputs = [ python3Packages.pytestCheckHook ];
  pythonImportsCheck = [ "bamosz.proxy" ];

  meta = {
    description = "Hungarian fund prices from BAMOSZ for Wealthfolio (proxy provider, exports)";
    homepage = "https://github.com/Fryczy/bamosz-scraper";
    mainProgram = "bamosz";
    platforms = lib.platforms.linux ++ lib.platforms.darwin;
  };
}
