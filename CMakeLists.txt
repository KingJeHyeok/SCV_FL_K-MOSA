cmake_minimum_required(VERSION 3.16)
project(dds_board_bench LANGUAGES CXX)

find_package(fastdds 3 REQUIRED)
find_package(fastcdr 2 REQUIRED)
find_package(OpenSSL REQUIRED COMPONENTS Crypto)
find_package(Threads REQUIRED)

add_executable(board_node src/board_node.cpp src/bundle.cpp)
target_compile_features(board_node PRIVATE cxx_std_17)
target_link_libraries(board_node PRIVATE fastdds fastcdr OpenSSL::Crypto Threads::Threads)
install(TARGETS board_node RUNTIME DESTINATION bin)

add_executable(live_bridge src/live_bridge.cpp)
target_compile_features(live_bridge PRIVATE cxx_std_17)
target_link_libraries(live_bridge PRIVATE fastdds fastcdr Threads::Threads)
install(TARGETS live_bridge RUNTIME DESTINATION bin)
