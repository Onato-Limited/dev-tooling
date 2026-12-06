- **Can't fail:** an assertion that holds whatever the code does, such as `assert True`, a value
  compared with itself, or a check that no exception was raised from a call that can't raise.
- **Tests the fake:** more set-up of fakes than assertions, or a fake standing in for the very
  code under test. Fake only what crosses a boundary the project doesn't own: the network, a
  service's API, the clock.
- **Name claims more:** the test's name promises behaviour its assertions don't check.
- **Repeats another:** a test that can fail only when another test in the diff fails too.
- **Pinned to the implementation:** assertions on internal calls or private state, where the
  public result would show the same thing.
- **Loose oracle:** a substring or prefix check on output whose whole text is known and short.
