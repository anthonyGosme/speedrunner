# The formula of the anthonyGosme/homebrew-speedrunner tap: the release's
# static Linux binary, or its universal macOS one, as packaging/update.sh
# writes it.
class Speedrunner < Formula
  desc "Preloaded Python, Ruby, PHP and Node command-line tools, forked per call"
  homepage "https://github.com/anthonyGosme/speedrunner"
  version "1.2.4"
  license any_of: ["MIT", "Apache-2.0"]

  on_macos do
    on_intel do
      url "https://github.com/anthonyGosme/speedrunner/releases/download/v1.2.4/speedrunner-universal-apple-darwin.tar.gz"
      sha256 "19874ded50e1c1cb49b55ffd78957d47baeec6d06d57c097eb50d0d7577d0b73"
    end
    on_arm do
      url "https://github.com/anthonyGosme/speedrunner/releases/download/v1.2.4/speedrunner-universal-apple-darwin.tar.gz"
      sha256 "19874ded50e1c1cb49b55ffd78957d47baeec6d06d57c097eb50d0d7577d0b73"
    end
  end

  on_linux do
    on_intel do
      url "https://github.com/anthonyGosme/speedrunner/releases/download/v1.2.4/speedrunner-x86_64-unknown-linux-musl.tar.gz"
      sha256 "fd131b2e1cff8a12ec1e236abaa5c05ffebcce940d12964416906f81c07cd43e"
    end
    on_arm do
      url "https://github.com/anthonyGosme/speedrunner/releases/download/v1.2.4/speedrunner-aarch64-unknown-linux-musl.tar.gz"
      sha256 "cae5cb5c760494f6c6ee981394cb7c15f5125301ef3adcbab53bb363cdb6a49e"
    end
  end

  def install
    bin.install "speedrunner"
    bin.install_symlink "speedrunner" => "srr"
  end

  test do
    assert_match version.to_s, shell_output("#{bin}/speedrunner --version")
    assert_match "speedrunner for zsh", shell_output("#{bin}/speedrunner init zsh")
  end
end
