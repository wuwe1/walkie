{
  description = "walkie: 手机经 tailnet 给电脑打电话";
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";
  outputs = { nixpkgs, ... }:
    let
      systems = [ "aarch64-darwin" ];
      forAll = f: nixpkgs.lib.genAttrs systems (s: f nixpkgs.legacyPackages.${s});
    in {
      devShells = forAll (pkgs: {
        # MLX 只有 Apple Silicon 的 wheel；python 3.12 是 mlx / aiortc 都有现成 wheel 的版本。nodejs 只跑通话页的测试；
        # xcodegen 从 ios/project.yml 生成 iOS 工程（Xcode 本身用系统装的）
        default = pkgs.mkShell { packages = [ pkgs.uv pkgs.python312 pkgs.ffmpeg pkgs.nodejs pkgs.xcodegen ]; };
      });
    };
}
