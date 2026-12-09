FROM docker.io/library/gradle:7.5-jdk11@sha256:c0e88aaad269f66a9db229423c460e1ffc9ef50da8dc113baa05d466c75852f4 AS build

COPY --chown=gradle:gradle build.gradle settings.gradle /home/gradle/frogwaf/
COPY --chown=gradle:gradle src/ /home/gradle/frogwaf/src/
WORKDIR /home/gradle/frogwaf
RUN gradle bootJar

FROM docker.io/library/eclipse-temurin:11-jdk-jammy@sha256:fa06af5287b6a06f90151cc8f1cedd3572616bba9ce73c0adc9f0591f4a9dba8

RUN apt-get update && apt-get install -y netcat-openbsd && rm -rf /var/lib/apt/lists/*

COPY flag.txt /flag.txt

RUN mv /flag.txt /flag-445efbbe792a8837fabdc97ee1b369fd.txt

RUN addgroup --system --gid 1000 app && adduser --system --group --uid 1000 app
COPY --chown=app:app --from=build /home/gradle/frogwaf/build/libs/*.jar /opt/frogwaf/
USER app
ENTRYPOINT ["java", "-jar", "/opt/frogwaf/frogwaf-0.0.1-SNAPSHOT.jar"]