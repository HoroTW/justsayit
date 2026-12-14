{
  description = "Local Parakeet voice dictation with Wayland overlay";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { nixpkgs, ... }:
    let
      system = "x86_64-linux";
      pkgs = nixpkgs.legacyPackages.${system};
      inherit (pkgs) lib;
      runtimeTools = with pkgs; [ wl-clipboard dotool ];
      gtkLibraries = with pkgs; [ glib gtk4 gtk4-layer-shell ];

      llamaPackages = {
        cpu = pkgs.python3Packages.llama-cpp-python;
        # nixpkgs exposes CUDA support, but not Vulkan.
        vulkan = pkgs.python3Packages.llama-cpp-python.overridePythonAttrs (old: {
          nativeBuildInputs = old.nativeBuildInputs ++ [ pkgs.shaderc ];
          buildInputs = old.buildInputs ++ [ pkgs.spirv-headers pkgs.vulkan-headers pkgs.vulkan-loader ];
          env = (old.env or {}) // {
            CMAKE_ARGS = (old.env.CMAKE_ARGS or "") + " -DGGML_VULKAN=1";
          };
        });
      };

      mkJustsayit = llm: pkgs.python3Packages.buildPythonApplication {
        pname = "justsayit";
        version = (builtins.fromTOML (builtins.readFile ./pyproject.toml)).project.version;
        pyproject = true;
        src = lib.cleanSource ./.;

        build-system = with pkgs.python3Packages; [ hatchling ];
        dependencies = with pkgs.python3Packages; [
          sherpa-onnx
          sounddevice
          numpy
          soxr
          websockets
          platformdirs
          pygobject3
          tomlkit
        ] ++ lib.optional (llm != null) llamaPackages.${llm};

        nativeBuildInputs = with pkgs; [ gobject-introspection wrapGAppsHook4 ];
        buildInputs = gtkLibraries ++ [ pkgs.pipewire ];

        # Fold the GTK environment into the Python wrapper instead of wrapping twice.
        dontWrapGApps = true;
        preFixup = ''
          makeWrapperArgs+=(
            "''${gappsWrapperArgs[@]}"
            "--suffix" "PATH" ":" "${lib.makeBinPath runtimeTools}"
            # Load layer-shell before GTK without re-executing the Nix wrapper.
            "--prefix" "LD_PRELOAD" ":" "${pkgs.gtk4-layer-shell}/lib/libgtk4-layer-shell.so"
            "--set" "_JUSTSAYIT_PRELOADED" "1"
            "--set-default" "ALSA_PLUGIN_DIR" "${pkgs.pipewire}/lib/alsa-lib"
            ${lib.optionalString (llm == "vulkan") ''
              # Add Mesa on non-NixOS hosts without replacing system drivers.
              "--suffix" "VK_ADD_DRIVER_FILES" ":" "${pkgs.mesa}/share/vulkan/icd.d"
            ''}
          )
        '';

        # nixpkgs installs sherpa-onnx without .dist-info metadata.
        dontCheckRuntimeDeps = true;
        doCheck = false;
      };
      justsayit = mkJustsayit null;
    in
    {
      packages.${system} = {
        default = justsayit;
        inherit justsayit;
        with-llm = mkJustsayit "cpu";
        with-llm-vulkan = mkJustsayit "vulkan";
        llama-cpp-python-vulkan = llamaPackages.vulkan;
      };

      devShells.${system}.default = pkgs.mkShell {
        nativeBuildInputs = with pkgs; [ gobject-introspection pkg-config ];
        packages = [ pkgs.uv pkgs.python3 ] ++ gtkLibraries ++ runtimeTools;
      };
    };
}
