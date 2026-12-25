# winlean Static Maven Repository

Public static Maven repository hosted via GitHub Pages:

```text
https://winlean.github.io/maven-repo
```

## Gradle Configuration

```kotlin
repositories {
    maven("https://winlean.github.io/maven-repo")
    mavenCentral()
}
```

## Managing Versions

- **Publish**: Libraries push staged Maven publications into this repository via `scripts/manage_static_maven.py merge`.
- **Delete**: Run the **Delete Maven Version** workflow from GitHub Actions, specifying the version and target coordinate (`all`, `groupId:artifactId`, or `groupId:prefix*`).
