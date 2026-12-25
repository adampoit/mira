{
  buildNpmPackage,
  importNpmLock,
  lib,
  makeWrapper,
  nodejs,
  src,
}:
buildNpmPackage {
  pname = "mira-pi-worker";
  version = "0.1.0";
  inherit src;

  # Uses the lockfile's own hashes, so Renovate can update it without Nix.
  npmDeps = importNpmLock {npmRoot = src;};
  npmConfigHook = importNpmLock.npmConfigHook;
  dontNpmBuild = true;
  nativeBuildInputs = [makeWrapper];

  doCheck = true;
  checkPhase = ''
    runHook preCheck
    node --test worker.test.js
    runHook postCheck
  '';

  installPhase = ''
    runHook preInstall
    mkdir -p $out/lib/mira-pi-worker $out/bin
    cp -r worker.js package.json node_modules $out/lib/mira-pi-worker/
    makeWrapper ${lib.getExe nodejs} $out/bin/mira-pi-worker \
      --add-flags $out/lib/mira-pi-worker/worker.js
    runHook postInstall
  '';

  meta = {
    description = "Pi agent worker for Mira code reviews";
    mainProgram = "mira-pi-worker";
  };
}
