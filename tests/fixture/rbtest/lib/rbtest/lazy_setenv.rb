module Rbtest
  # As bundler.rb, or Homebrew's openssl.rb: variables set, changed and
  # deleted as the file loads, from what the environment held.
  module LazySetenv
    ENV["RBTEST_SET_AT_LOAD"] = "from #{ENV.fetch("RBTEST_SOURCE", "nowhere")}"
    ENV["RBTEST_CHANGED_AT_LOAD"] = "#{ENV["RBTEST_CHANGED_AT_LOAD"]}+changed" if ENV.key?("RBTEST_CHANGED_AT_LOAD")
    ENV.delete("RBTEST_DROP_AT_LOAD")
  end
end
