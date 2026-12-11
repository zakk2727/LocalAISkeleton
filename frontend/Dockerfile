# Build Stage
FROM node:24-alpine

WORKDIR /ai-platform/frontend

# Cache dependencies separately from source code
COPY /frontend/package.json .
RUN npm install

COPY frontend/ /ai-platform/frontend/

# Copy source and build production bundle
#COPY . .
#RUN npm run build

EXPOSE 3001

CMD ["npm", "run", "dev", "--", "--host", "0.0.0.0"]

# Production Stage
#FROM nginx:alpine

# Copy Vite build output
#COPY --from=build /app/dist /usr/share/nginx/html

#CMD ["nginx", "-g", "daemon off;"]

# Build Stage
#FROM node:22-alpine AS build
#WORKDIR /app
#COPY package.json .
#RUN npm install
#COPY . .
#RUN npm run build

# Production Stage
#FROM nginx:alpine
#COPY --from=build /app/dist /usr/share/nginx/html
#EXPOSE 3001
#CMD ["nginx", "-g", "daemon off;"]
